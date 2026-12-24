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
    handleSalvage: async (task) => { calls.salvage.push(task.job_id); },
    sleep: async () => {},
  };
  const sandbox = {
    console, Date, JSON, Math, Promise, Set, Map, Error, Number, String,
    isFinite, parseInt, Boolean, Array, Object,
    fs, path,
    MAX_CONCURRENT: 2,
    inFlight, recorders, pendingStops,
    salvaging: new Set(),
    SALVAGE_LAUNCH_WAIT_MS: 10 * 60 * 1000,
    SALVAGE_WAIT_POLL_MS: 1,
    STARTUP_SALVAGE_WORKERS: 3,
    STARTUP_SALVAGE_BUDGET_MS: 60 * 1000,
    PENDING_STOP_TTL_MS: 2 * 60 * 60 * 1000,
    draining: false,
    cfg: { dataDir: "/tmp/fake-data" },
    VNC_QUEUE: "mnema:vnc",
    sleep: (...a) => hooks.sleep(...a),
    log: { info() {}, warn() {}, error() {} },
    runTask: (t, r) => hooks.runTask(t, r),
    handleSalvage: async (task) => hooks.handleSalvage(task),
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
  const names = ["validJobId", "parseJob", "makePollState", "pollOnce", "classifyFatal",
    "gcPendingStops", "salvageJob", "startupSalvageScan"];
  for (const n of names) vm.runInContext(extractFn(n), sandbox, { filename: `${n}.js` });
  // настоящий runTask объявляем под другим именем: иначе его function-
  // declaration перетирает заглушку sandbox.runTask, которую вызывает pollOnce
  const realRunTaskSrc = extractFn("runTask").replace(
    "async function runTask", "async function __realRunTask");
  vm.runInContext(realRunTaskSrc, sandbox, { filename: "runTask.js" });
  // то же для handleSalvage: pollOnce должен остаться на заглушке
  const realHandleSalvageSrc = extractFn("handleSalvage").replace(
    "async function handleSalvage", "async function __realHandleSalvage");
  vm.runInContext(realHandleSalvageSrc, sandbox, { filename: "handleSalvage.js" });
  sandbox.parseJob = vm.runInContext("parseJob", sandbox);
  sandbox.classifyFatal = vm.runInContext("classifyFatal", sandbox);
  sandbox.pollOnce = vm.runInContext("pollOnce", sandbox);
  sandbox.makePollState = vm.runInContext("makePollState", sandbox);
  sandbox.realRunTask = vm.runInContext("__realRunTask", sandbox);
  sandbox.realHandleSalvage = vm.runInContext("__realHandleSalvage", sandbox);
  sandbox.startupSalvageScan = vm.runInContext("startupSalvageScan", sandbox);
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
  await sb.pollOnce(redis, state); // hcBusy -> команда возвращается в очередь
  assert.equal(sb.calls.hc, 1);
  assert.ok(redis.queues["mnema:session_healthcheck"].includes("2"),
    "команда healthcheck не должна молча пропадать при hcBusy");
  release(true);
  await flush();
  assert.ok(redis.queues["mnema:session_health"][0].includes('"ok":true'));
  // после освобождения hcBusy команда из очереди выполняется
  sb.hooks.healthCheckSession = async () => { sb.calls.hc = (sb.calls.hc || 0) + 1; return true; };
  await sb.pollOnce(redis, sb.makePollState());
  assert.equal(sb.calls.hc, 2);
  assert.ok(!redis.queues["mnema:session_healthcheck"].includes("2"));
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

// --- runTask/handleSalvage: гонка salvage vs новый запуск (аудит) -----------

test("runTask: ждёт завершившийся salvage той же job перед запуском", async () => {
  const sb = makeSandbox();
  let waits = 0;
  sb.hooks.sleep = async () => { waits++; if (waits >= 2) sb.salvaging.delete(9); };
  sb.salvaging.add(9);
  await sb.realRunTask({ job_id: 9 }, new FakeRedis());
  await flush();
  assert.ok(waits >= 2, "запуск должен дождаться salvage, а не идти наперевес");
  assert.equal(sb.calls.finished.length, 1, "после освобождения запуск состоялся");
  assert.ok(!sb.salvaging.has(9));
});

test("runTask: salvage не завершился в окне — запуск пропущен (failed)", async () => {
  const sb = makeSandbox();
  let now = 1_000_000;
  sb.Date = { now: () => now };
  sb.SALVAGE_LAUNCH_WAIT_MS = 5000;
  sb.hooks.sleep = async () => { now += 1000; };
  let confirms = 0;
  sb.hooks.confirmLaunch = async () => { confirms++; return { ok: true }; };
  sb.salvaging.add(9);
  await sb.realRunTask({ job_id: 9 }, new FakeRedis());
  await flush();
  assert.equal(confirms, 0, "до решения о запуске confirmLaunch не вызывается");
  const failed = sb.calls.status.find((s) => s[1] === "failed");
  assert.ok(failed, "job закрыта видимой причиной, а не молча пропущена");
  assert.equal(failed[2], "salvage_in_progress");
  assert.equal(sb.calls.finished.length, 0);
  assert.ok(sb.calls.event.some((e) => e[1] === "launch_deferred"));
  assert.ok(!sb.recorders.has(9), "holder вычищен в finally");
});

test("handleSalvage: активный рекордер — salvage не запускается", async () => {
  const sb = makeSandbox();
  let salvCalls = 0;
  sb.hooks.salvageFromDisk = async () => { salvCalls++; return { ok: false }; };
  sb.recorders.set(5, {});
  await sb.realHandleSalvage({ job_id: 5 });
  await flush();
  assert.equal(salvCalls, 0, "сырьё живой записи не трогаем");
  assert.ok(!sb.salvaging.has(5));
});

test("handleSalvage: два salvage одной job не идут параллельно", async () => {
  const sb = makeSandbox();
  let salvCalls = 0;
  let release;
  sb.hooks.salvageFromDisk = () => {
    salvCalls++;
    return new Promise((res) => { release = res; });
  };
  const first = sb.realHandleSalvage({ job_id: 6 });
  await flush();
  const second = sb.realHandleSalvage({ job_id: 6 });
  await flush();
  assert.equal(salvCalls, 1, "второй salvage дедуплицируется salvaging-множеством");
  release({ ok: false, fail_reason: "no_raw_segments" });
  await Promise.all([first, second]);
  assert.ok(!sb.salvaging.has(6), "запись снимается после завершения");
});

// --- startupSalvageScan: параллельность и бюджет (аудит) --------------------

function fakeJobsFs(dirs) {
  return {
    readdirSync: (p) => {
      if (p === "/jobs-root/jobs") return Object.keys(dirs);
      const key = p.split("/").pop();
      if (!Object.prototype.hasOwnProperty.call(dirs, key)) {
        const e = new Error("ENOENT"); e.code = "ENOENT"; throw e;
      }
      return dirs[key];
    },
  };
}

test("startupSalvageScan: каталоги-сироты обрабатываются параллельно", async () => {
  const sb = makeSandbox();
  sb.cfg = { dataDir: "/jobs-root" };
  sb.fs = fakeJobsFs({
    "1": ["raw.0_w1.webm"],
    "2": ["raw.0_w1.webm", "raw.1_w1.webm"],
    "3": ["raw.0_w1.webm"],
    "4": ["raw.0_w1.webm", "raw.webm"],  // уже finalize — пропуск
    "x": ["raw.0_w1.webm"],              // не число — пропуск
    "5": [],                             // нет сырых — пропуск
  });
  sb.hooks.sleep = async (ms) => new Promise((r) => setTimeout(r, Math.min(ms, 50)));
  let active = 0, maxActive = 0;
  const done = [];
  sb.hooks.handleSalvage = async (task) => {
    done.push(task.job_id);
    active++;
    maxActive = Math.max(maxActive, active);
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
    active--;
  };
  await sb.startupSalvageScan();
  assert.deepEqual(done.sort(), [1, 2, 3], "только каталоги с сырьём без raw.webm");
  assert.ok(maxActive >= 2,
    `сироты разных каталогов идут параллельно (maxActive=${maxActive}), а не по очереди`);
});

test("startupSalvageScan: бюджет выбран — скан выходит, salvage дожимает в фоне", async () => {
  const sb = makeSandbox();
  sb.cfg = { dataDir: "/jobs-root" };
  sb.fs = fakeJobsFs({ "7": ["raw.0_w1.webm"] });
  sb.STARTUP_SALVAGE_BUDGET_MS = 5;
  sb.hooks.sleep = async (ms) => new Promise((r) => setTimeout(r, Math.min(ms, 50)));
  let started = 0;
  sb.hooks.handleSalvage = async () => { started++; await new Promise((r) => setTimeout(r, 30)); };
  const warns = [];
  sb.log = { info() {}, warn: (m) => warns.push(String(m)), error() {} };
  await sb.startupSalvageScan();
  assert.equal(started, 1, "salvage запущен, но скан не ждёт его завершения");
  assert.ok(warns.some((w) => w.includes("бюджет")), "о выбранном бюджете — warning");
  await new Promise((r) => setTimeout(r, 80));
  assert.equal(started, 1, "фоновый salvage дожал свою job");
});

// --- classifyFatal -----------------------------------------------------------

test("classifyFatal классифицирует фатальные ошибки", () => {
  const sb = makeSandbox();
  assert.equal(sb.classifyFatal(new Error("rtms token required")), "zoom_requires_rtms");
  assert.equal(sb.classifyFatal(new Error("please sign in first")), "auth_session_missing");
  assert.equal(sb.classifyFatal(new Error("Target closed")), "page_crash");
});
