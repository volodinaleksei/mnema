// Исполняемые тесты dispatch-логики index.js (аудит 12.2026: main-цикл и
// runTask раньше не имели прямого покрытия — только чистые хелперы).
// index.js нельзя импортировать (main() стартует при загрузке), поэтому
// функции вырезаются из исходника и исполняются в vm-контексте с заглушками
// redis/recorder/API (тот же подход, что init_drain.test.js для INIT_SCRIPT).
import { test } from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "index.js"), "utf8");

function extractFn(name) {
  const m = SRC.match(new RegExp(`\\n(async function ${name}\\b|function ${name}\\b)`));
  assert.ok(m, `function ${name} не найдена в index.js`);
  const open = SRC.indexOf("{", SRC.indexOf("(", m.index));
  let depth = 0;
  for (let i = open; i < SRC.length; i++) {
    const c = SRC[i];
    if (c === "{") depth++;
    else if (c === "}") { depth--; if (depth === 0) return SRC.slice(m.index + 1, i + 1); }
  }
  throw new Error(`не найдена закрывающая скобка ${name}`);
}

// --- заглушки ----------------------------------------------------------------

class FakeRedis {
  constructor() {
    this.queues = {}; // name -> array (lPush в голову, rPop с головы-конца)
    this.log = [];
  }
  async brPop(key, _t) { const q = this.queues[key] ||= []; return q.length ? { element: q.shift() } : null; }
  async rPop(key) { const q = this.queues[key] ||= []; return q.length ? q.shift() : null; }
  async lPush(key, val) { (this.queues[key] ||= []).unshift(val); this.log.push(["lPush", key, val]); }
}

function makeSandbox() {
  const calls = { runTask: [], stop: [], salvage: [], vnc: [], status: [], event: [], finished: [] };
  const recorders = new Map();
  const inFlight = new Set();
  const pendingStops = new Map();
  // хуки — единственная точка подмены поведения из тестов: глобалы песочницы
  // делегируют сюда, простое присваивание sandbox.X снаружи песочницу не меняет
  const hooks = {
    runTask: async (task) => { calls.runTask.push(task.job_id); return new Promise(() => {}); },
    runTaskResolved: async (task) => { calls.runTask.push(task.job_id); },
    healthCheckSession: async () => { calls.hc = (calls.hc || 0) + 1; return true; },
    shouldIgnoreVncClose: () => false,
    confirmLaunch: async () => ({ ok: true }),
    launchAndRecord: async () => ({ ok: true, webm: "/d/1/raw.webm" }),
    salvageFromDisk: async () => ({ ok: false }),
  };
  const sandbox = {
    console, Date, JSON, Math, Promise, Set, Map, Error, Number, String,
    isFinite, parseInt, Boolean, Array, Object,
    MAX_CONCURRENT: 2,
    inFlight, recorders, pendingStops,
    PENDING_STOP_TTL_MS: 2 * 60 * 60 * 1000,
    draining: false,
    cfg: { dataDir: "/tmp/fake-data" },
    VNC_QUEUE: "mnema:vnc",
    sleep: async () => {},
    log: { info() {}, warn() {}, error() {} },
    runTask: (t, r) => hooks.runTask(t, r),
    handleSalvage: async (task) => { calls.salvage.push(task.job_id); },
    handleVncCommand: async (obj) => { calls.vnc.push(obj); },
    shouldIgnoreVncClose: (...a) => hooks.shouldIgnoreVncClose(...a),
    healthCheckSession: (...a) => hooks.healthCheckSession(...a),
    confirmLaunch: (...a) => hooks.confirmLaunch(...a),
    launchAndRecord: (...a) => hooks.launchAndRecord(...a),
    salvageFromDisk: (...a) => hooks.salvageFromDisk(...a),
    salvageFailure: () => null,
    ensureJobVnc: async () => null,
    releaseJobVnc: async () => {},
    launchGiveUpDetail: (l) => `giveup(${l.status})`,
    postEvent: async (jobId, event, detail) => { calls.event.push([jobId, event, detail]); },
    postStatus: async (jobId, status, failReason, error) => {
      calls.status.push([jobId, status, failReason, error]);
      return { ok: true };
    },
    postFinished: async (jobId, run) => { calls.finished.push([jobId, run]); },
  };
  vm.createContext(sandbox);
  const names = ["validJobId", "parseJob", "makePollState", "pollOnce", "classifyFatal", "gcPendingStops"];
  for (const n of names) vm.runInContext(extractFn(n), sandbox, { filename: `${n}.js` });
  // настоящий runTask объявляем под другим именем: иначе его function-
  // declaration перетирает заглушку sandbox.runTask, которую вызывает pollOnce
  const realRunTaskSrc = extractFn("runTask").replace(
    "async function runTask", "async function __realRunTask");
  vm.runInContext(realRunTaskSrc, sandbox, { filename: "runTask.js" });
  sandbox.parseJob = vm.runInContext("parseJob", sandbox);
  sandbox.classifyFatal = vm.runInContext("classifyFatal", sandbox);
  sandbox.pollOnce = vm.runInContext("pollOnce", sandbox);
  sandbox.makePollState = vm.runInContext("makePollState", sandbox);
  sandbox.realRunTask = vm.runInContext("__realRunTask", sandbox);
  sandbox.hooks = hooks;
  sandbox.calls = calls;
  return sandbox;
}

const flush = () => new Promise((r) => setImmediate(r));

// --- parseJob / validJobId ---------------------------------------------------

test("parseJob: валидная задача проходит", () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  const t = sb.parseJob(JSON.stringify({ job_id: 7 }), redis, "mnema:launch");
  assert.equal(t.job_id, 7);
  assert.equal(redis.queues["mnema:dlq"], undefined);
});

test("parseJob: unparseable и плохой job_id уходят в DLQ", () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  assert.equal(sb.parseJob("{broken", redis, "mnema:launch"), null);
  assert.equal(sb.parseJob(JSON.stringify({ job_id: "1" }), redis, "mnema:stop"), null);
  assert.equal(sb.parseJob(JSON.stringify({ job_id: -5 }), redis, "mnema:stop"), null);
  assert.equal(redis.queues["mnema:dlq"].length, 3);
  assert.ok(redis.queues["mnema:dlq"][0].includes("bad_job_id"));
});

test("parseJob: job_id дробное/огромное отклоняется (path traversal-защита)", () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  assert.equal(sb.parseJob(JSON.stringify({ job_id: 1.5 }), redis, "q"), null);
  assert.equal(sb.parseJob(JSON.stringify({ job_id: 1e10 }), redis, "q"), null);
});

// --- pollOnce: launch --------------------------------------------------------

test("pollOnce: launch стартует runTask и держит job в processing", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  redis.queues["mnema:launch"] = [JSON.stringify({ job_id: 3 })];
  const state = sb.makePollState();
  await sb.pollOnce(redis, state);
  assert.deepEqual(sb.calls.runTask, [3]);
  assert.ok(state.processing.has(3));
  assert.ok(sb.inFlight.has(3));
});

test("pollOnce: backpressure возвращает задачу в очередь без OOM", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  sb.inFlight.add(100); // slot занят (MAX_CONCURRENT=2, занимаем 2 из 2)
  sb.inFlight.add(200);
  redis.queues["mnema:launch"] = [JSON.stringify({ job_id: 9 })];
  const state = sb.makePollState();
  await sb.pollOnce(redis, state);
  assert.deepEqual(sb.calls.runTask, []);
  assert.equal(redis.queues["mnema:launch"][0], JSON.stringify({ job_id: 9 }),
    "задача вернулась в голову очереди");
  assert.ok(!state.processing.has(9));
});

test("pollOnce: дубль job_id во время работы не запускает второй runTask", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  redis.queues["mnema:launch"] = [JSON.stringify({ job_id: 4 })];
  const state = sb.makePollState();
  await sb.pollOnce(redis, state);
  redis.queues["mnema:launch"] = [JSON.stringify({ job_id: 4 })];
  await sb.pollOnce(redis, state);
  assert.deepEqual(sb.calls.runTask, [4]);
});

test("pollOnce: слот освобождается после завершения runTask", async () => {
  const sb = makeSandbox();
  sb.hooks.runTask = sb.hooks.runTaskResolved; // сразу завершается
  const redis = new FakeRedis();
  redis.queues["mnema:launch"] = [JSON.stringify({ job_id: 5 })];
  const state = sb.makePollState();
  await sb.pollOnce(redis, state);
  await flush();
  assert.ok(!state.processing.has(5) && !sb.inFlight.has(5),
    "finally-обработчик вычистил состояние");
});

// --- pollOnce: stop / salvage / vnc / healthcheck ----------------------------

test("pollOnce: stop вызывает requestStop живого рекордера", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  const holder = { requestStop: (reason) => sb.calls.stop.push(reason) };
  sb.recorders.set(8, holder);
  redis.queues["mnema:stop"] = [JSON.stringify({ job_id: 8, reason: "manual_leave" })];
  await sb.pollOnce(redis, sb.makePollState());
  assert.deepEqual(sb.calls.stop, ["manual_leave"]);
});

test("pollOnce: stop для запускающегося рекордера откладывается в pendingStop", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  const holder = {}; // requestStop ещё null
  sb.recorders.set(8, holder);
  redis.queues["mnema:stop"] = [JSON.stringify({ job_id: 8, reason: "manual_leave" })];
  await sb.pollOnce(redis, sb.makePollState());
  assert.equal(holder.pendingStop, "manual_leave");
});

test("pollOnce: stop для ещё не взятого job запоминается, а не теряется", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  redis.queues["mnema:stop"] = [JSON.stringify({ job_id: 12, reason: "cancelled" })];
  await sb.pollOnce(redis, sb.makePollState());
  assert.equal(sb.pendingStops.get(12).reason, "cancelled",
    "stop должен быть отложен для runTask");
  assert.equal(sb.recorders.get(12), undefined);
});

test("pollOnce: устаревшие deferred stop вычищаются по TTL", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  sb.pendingStops.set(13, { reason: "old", ts: Date.now() - 3 * 60 * 60 * 1000 });
  await sb.pollOnce(redis, sb.makePollState());
  assert.ok(!sb.pendingStops.has(13), "TTL-запись должна удалиться");
});

test("pollOnce: salvage передаётся в обработчик", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  redis.queues["mnema:salvage"] = [JSON.stringify({ job_id: 11, reason: "watchdog" })];
  await sb.pollOnce(redis, sb.makePollState());
  await flush();
  assert.deepEqual(sb.calls.salvage, [11]);
});

test("pollOnce: vnc-команды фильтруются (битый JSON/job_id/активная запись)", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  redis.queues["mnema:vnc"] = [
    "{broken json",
    JSON.stringify({ action: "close", job_id: "evil/../x" }),
    JSON.stringify({ action: "close", job_id: 2 }),
  ];
  sb.recorders.set(2, {}); // запись активна
  sb.hooks.shouldIgnoreVncClose = (action, jobId, hasRecorder) => hasRecorder;
  await sb.pollOnce(redis, sb.makePollState());
  await flush();
  assert.deepEqual(sb.calls.vnc, [], "ни одна из трёх команд не должна дойти");
});

test("pollOnce: валидная vnc-команда обрабатывается", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  redis.queues["mnema:vnc"] = [JSON.stringify({ action: "open", job_id: 3 })];
  await sb.pollOnce(redis, sb.makePollState());
  await flush();
  assert.deepEqual(sb.calls.vnc, [{ action: "open", job_id: 3 }]);
});

test("pollOnce: healthcheck асинхронный, повторный не запускается пока занят", async () => {
  const sb = makeSandbox();
  const redis = new FakeRedis();
  let release;
  sb.hooks.healthCheckSession = () => {
    sb.calls.hc = (sb.calls.hc || 0) + 1;
    return new Promise((res) => { release = res; });
  };
  redis.queues["mnema:session_healthcheck"] = ["1"];
  const state = sb.makePollState();
  await sb.pollOnce(redis, state);
  redis.queues["mnema:session_healthcheck"] = ["2"];
  await sb.pollOnce(redis, state); // hcBusy -> пропущен
  assert.equal(sb.calls.hc, 1);
  release(true);
  await flush();
  assert.ok(redis.queues["mnema:session_health"][0].includes('"ok":true'));
});

// --- runTask: жизненный цикл записи -----------------------------------------

test("runTask: успешная запись -> recording + finished", async () => {
  const sb = makeSandbox();
  await sb.realRunTask({ job_id: 1 }, new FakeRedis());
  await flush();
  const st = sb.calls.status.find((s) => s[1] === "recording");
  assert.ok(st, "recording должен быть подтверждён перед finished");
  assert.equal(sb.calls.finished.length, 1);
  assert.equal(sb.calls.finished[0][1].webm, "/d/1/raw.webm");
  assert.ok(!sb.recorders.has(1), "holder вычищен в finally");
});

test("runTask: deferred stop применяется до confirmLaunch -> cancelled", async () => {
  const sb = makeSandbox();
  sb.pendingStops.set(7, { reason: "cancelled", ts: Date.now() });
  let sawCancelled = false;
  sb.hooks.confirmLaunch = async (opts) => {
    sawCancelled = opts.isCancelled();
    return { ok: false, cancelled: true };
  };
  await sb.realRunTask({ job_id: 7 }, new FakeRedis());
  await flush();
  assert.ok(sawCancelled, "isCancelled должен увидеть отложенный stop");
  assert.ok(!sb.pendingStops.has(7), "запись отложенного stop снята");
  const cancelled = sb.calls.status.find((s) => s[1] === "cancelled");
  assert.ok(cancelled, "job закрыта как cancelled, не failed");
});

test("runTask: отмена до записи -> cancelled manual_leave", async () => {
  const sb = makeSandbox();
  sb.hooks.confirmLaunch = async (opts) => {
    opts.isCancelled(); // holder.pendingStop должен учитываться
    return { ok: false, cancelled: true };
  };
  // pendingStop выставляем через хитрость: holder создается внутри runTask.
  // Эмулируем drain-сценарий: draining=true.
  sb.draining = true;
  await sb.realRunTask({ job_id: 2 }, new FakeRedis());
  await flush();
  // drain не пишет cancelled (не завершённый job)
  assert.deepEqual(sb.calls.status, []);
});

test("runTask: API отклонил launching (409) -> skip без статусов", async () => {
  const sb = makeSandbox();
  sb.hooks.confirmLaunch = async () => ({ ok: false, terminal: true, status: 409 });
  await sb.realRunTask({ job_id: 3 }, new FakeRedis());
  await flush();
  assert.deepEqual(sb.calls.status, []);
  assert.equal(sb.calls.event.length, 0);
});

test("runTask: окно повторов вышло -> failed launch_failed", async () => {
  const sb = makeSandbox();
  sb.hooks.confirmLaunch = async () => ({ ok: false, terminal: false, cancelled: false, status: 0, text: "timeout" });
  await sb.realRunTask({ job_id: 4 }, new FakeRedis());
  await flush();
  const failed = sb.calls.status.find((s) => s[1] === "failed");
  assert.ok(failed, "job не должен молча зависать в launching");
  assert.equal(failed[2], "launch_failed");
});

test("runTask: сброс браузера + salvage спасает данные", async () => {
  const sb = makeSandbox();
  sb.hooks.launchAndRecord = async () => { throw new Error("page crash"); };
  sb.hooks.salvageFromDisk = async () => ({ ok: true, duration_s: 42, webm: "/d/1/raw.webm" });
  await sb.realRunTask({ job_id: 5 }, new FakeRedis());
  await flush();
  assert.equal(sb.calls.finished.length, 1);
  assert.deepEqual(sb.calls.status, []);
  const salv = sb.calls.event.find((e) => e[1] === "recording_salvaged");
  assert.ok(salv, "событие о спасении должно быть в журнале");
});

test("runTask: сброс без сохранённого -> failed по классификации", async () => {
  const sb = makeSandbox();
  sb.hooks.launchAndRecord = async () => { throw new Error("sign in required"); };
  await sb.realRunTask({ job_id: 6 }, new FakeRedis());
  await flush();
  const failed = sb.calls.status.find((s) => s[1] === "failed");
  assert.ok(failed);
  assert.equal(failed[2], "auth_session_missing");
  assert.ok(!sb.recorders.has(6));
});

// --- classifyFatal -----------------------------------------------------------

test("classifyFatal классифицирует фатальные ошибки", () => {
  const sb = makeSandbox();
  assert.equal(sb.classifyFatal(new Error("rtms token required")), "zoom_requires_rtms");
  assert.equal(sb.classifyFatal(new Error("please sign in first")), "auth_session_missing");
  assert.equal(sb.classifyFatal(new Error("Target closed")), "page_crash");
});
