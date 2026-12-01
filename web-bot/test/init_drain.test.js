// Тест протокола drain/ack/gap в INIT_SCRIPT (recorder.js) БЕЗ playwright:
// вырываем строку INIT_SCRIPT, выполняем в vm-контексте с заглушками
// MediaRecorder/AudioContext/RTCPeerConnection и проверяем ключевую логику
// защищающую аудио от потери: не-деструктивный drain, идемпотентный
// ack, gap по retention, revive мёртвого пайплайна.
import { test } from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(path.join(__dirname, "..", "src", "recorder.js"), "utf8");
const startTag = "const INIT_SCRIPT = `";
const s = src.indexOf(startTag);
const e = src.indexOf("`;", s);
const SCRIPT = src.slice(s + startTag.length, e);

function b64(str) { return Buffer.from(str, "utf8").toString("base64"); }
function unb64(d) { return Buffer.from(d, "base64").toString("utf8"); }

// Минимальный dom-browser: AudioContext с 'running', MediaRecorder записывает
// чанки вручную (emit). window = globalThis контекста (INIT_SCRIPT пишет
// и window.X, и голые crypto/Date/MediaRecorder).
function makeCtx() {
  class FakeMediaStream {
    constructor(t) { this._t = t || []; }
    getAudioTracks() { return this._t; }
    getVideoTracks() { return []; }
  }
  class FakeAudioContext {
    constructor() { this.state = "running"; }
    resume() { this.state = "running"; return Promise.resolve(); }
    close() { this.state = "closed"; return Promise.resolve(); }
    createMediaStreamDestination() { return { stream: new FakeMediaStream([{}]) }; }
    createAnalyser() {
      return { fftSize: 2048, connect() {},
        getFloatTimeDomainData(a) { for (let i = 0; i < a.length; i++) a[i] = 0.1; } };
    }
  }
  FakeAudioContext.prototype.createMediaStreamSource = function () {
    return { connect() {} };
  };
  class FakeMediaRecorder {
    constructor(stream) {
      this.stream = stream; this.state = "inactive";
      FakeMediaRecorder.last = this;
    }
    start() { this.state = "recording"; }
    stop() { this.state = "inactive"; if (this.onstop) this.onstop(); }
    // вызов симулирует ondataavailable с данными
    emit(sizeStr) {
      const u8 = new Uint8Array(Buffer.from(sizeStr, "utf8"));
      const ab = u8.buffer.slice(u8.byteOffset, u8.byteOffset + u8.byteLength);
      const data = { size: sizeStr.length, arrayBuffer: () => Promise.resolve(ab) };
      this.ondataavailable({ data });
    }
  }
  const sandbox = {
    navigator: { mediaDevices: {} },
    crypto: { randomUUID: () => "doc-1" },
    btoa: (b) => Buffer.from(b, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    setTimeout: () => 0, clearTimeout: () => {},
    setInterval: () => 0, clearInterval: () => {},
    MediaRecorder: FakeMediaRecorder,
    AudioContext: FakeAudioContext,
    RTCPeerConnection: class { addEventListener() {} addTrack() {} },
    HTMLMediaElement: class { static get srcObject() { return null; } },
    MediaStream: FakeMediaStream,
  };
  vm.createContext(sandbox);
  vm.runInContext("window = globalThis;", sandbox);
  vm.runInContext(SCRIPT, sandbox);
  return { win: sandbox, MediaRecorder: FakeMediaRecorder };
}

// Создаст пайплайн как в реальности: attach аудио-дорожки создаёт AudioContext
// (patched createMediaStreamSource), затем __mnemaArm открывает окно 1 с rec.
function armPipeline(t) {
  const ac = new t.win.AudioContext();
  ac.createMediaStreamSource(new t.win.MediaStream([{ kind: "audio" }]));
  t.win.__mnemaArm();
  return t.MediaRecorder.last;
}

test("__mnemaDrain не деструктивен: чанки живут до ack", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  rec.emit("AAA");   // 3 байта
  await new Promise((r) => setImmediate(r));
  const d1 = t.win.__mnemaDrain();
  assert.ok(d1.wins["1"], "окно 1 должно содержать entry");
  assert.equal(t.win.__mnemaStatus().win, 1);
  const d2 = t.win.__mnemaDrain();
  assert.deepEqual(d2.wins["1"], d1.wins["1"], "повторный drain без ack даёт те же чанки");
});

test("__mnemaAck удаляет только подтверждённое, остальное ждёт", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  rec.emit("AA"); rec.emit("BB"); rec.emit("CC");
  await new Promise((r) => setImmediate(r));
  // 3 чанка по 2 байта: off 0/2/4
  let d = t.win.__mnemaDrain();
  assert.equal(d.wins["1"].length, 3);
  // ack только первому чанку (upTo=2): остаются второй и третий
  t.win.__mnemaAck({ 1: 2 });
  d = t.win.__mnemaDrain();
  assert.equal(d.wins["1"].length, 2, "удалился только ack-нутый chunk");
  assert.equal(d.wins["1"][0].off, 2, "схема началась с не-ackнутого");
  // ack за все -> пустые wins
  t.win.__mnemaAck({ 1: 6 });
  d = t.win.__mnemaDrain();
  assert.equal(d.wins["1"], undefined, "всё ack-нуто — wins пуст");
});

test("drain с незавершённым chunk останавливается (порядок не нарушается)", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  rec.emit("AA");
  // второй chunk с вечно-висящим arrayBuffer (b64 не придёт)
  rec.ondataavailable({ data: { size: 2, arrayBuffer: () => new Promise(() => {}) } });
  await new Promise((r) => setImmediate(r));
  const d = t.win.__mnemaDrain();
  const entries = d.wins["1"] || [];
  assert.equal(entries.length, 1, "только заполненный chunk попадает в drain");
  assert.equal(unb64(entries[0].b64), "AA");
  assert.ok(!entries.some((x) => x.gap), "незавершённый chunk не gap, а стоп");
});

test("__mnemaReviveIfStalled сигналит когда MediaRecorder умер", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  assert.equal(t.win.__mnemaReviveIfStalled(), false, "живой пайплайн — false");
  rec.state = "inactive"; // симуляция смерти MediaRecorder
  assert.equal(t.win.__mnemaReviveIfStalled(), true, "умер — true");
});

test("__mnemaReviveIfStalled оживляет: новое окно и новый rec", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  rec.state = "inactive";
  t.win.__mnemaReviveIfStalled();
  await new Promise((r) => setImmediate(r));
  const st = t.win.__mnemaStatus();
  assert.equal(st.win, 2, "revive открыл окно 2");
  assert.equal(st.recording, true, "новый MediaRecorder пишет");
});

test("__mnemaStatus даёт unackedBytes и ctxState для disk-guard", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  rec.emit("AAAA");
  await new Promise((r) => setImmediate(r));
  const st = t.win.__mnemaStatus();
  assert.equal(st.recording, true);
  assert.equal(st.win, 1);
  assert.equal(st.ctxState, "running");
  assert.equal(st.unackedBytes, 4);
  t.win.__mnemaAck({ 1: 4 });
  assert.equal(t.win.__mnemaStatus().unackedBytes, 0);
});

test("retention: давние не-ack чанки вычищаются, образуя gap marker", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  // 60 MB не-ack чанков (сверх RETENTION_CAP=32MB, chunk ~1MB)
  const mb = "x".repeat(1024 * 1024);
  for (let i = 0; i < 60; i++) rec.emit(mb);
  await new Promise((r) => setImmediate(r));
  const st = t.win.__mnemaStatus();
  assert.ok(st.unackedBytes <= 32.7 * 1024 * 1024,
    `удержано ${st.unackedBytes} не должно превышать кап`);
  assert.ok(st.unackedBytes > 1024 * 1024, "свежие чанки сохранены");
  const d = t.win.__mnemaDrain();
  // первые entries — gap (вырезано по retention), последние — b64
  assert.ok(d.wins["1"].some((x) => x.gap), "должен быть gap-маркер вырванных");
  assert.ok(d.wins["1"].some((x) => x.b64), "свежие чанки с b64");
});

test("gap по retention: данные на конце окна сохранены (59 MB с b64)", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  const mb = "x".repeat(1024 * 1024);
  for (let i = 0; i < 60; i++) rec.emit(mb);
  await new Promise((r) => setImmediate(r));
  const d = t.win.__mnemaDrain();
  const entries = d.wins["1"];
  // последний entry = связный 1MB chunk в конце окна (off = 59MB)
  const lastReal = [...entries].reverse().find((x) => x.b64);
  assert.ok(lastReal);
  assert.equal(lastReal.off, 59 * 1024 * 1024);
  assert.equal(lastReal.len, 1024 * 1024);
  // gap-покрытие: сумма gap >= вырванного; сумма gap+b64 даёт полный
  // покров окна (gap->нули, b64->payload: идемпотентно в writeEntry)
  let gap = 0;
  for (const e of entries) if (e.gap) gap += e.len;
  assert.ok(gap >= 20 * 1024 * 1024);
});

test("__mnemaStopAll останавливает пайплайн: rec.stop + ctx.close, stopped=true", async () => {
  const t = makeCtx();
  const rec = armPipeline(t);
  rec.emit("AA");
  await new Promise((r) => setImmediate(r));
  assert.equal(t.win.__mnemaStopAll(), true);
  const st = t.win.__mnemaStatus();
  assert.equal(st.stopped, true);
  assert.equal(st.recording, false);
  assert.equal(st.ctxState, "closed");
  // сброшенный до stop chunk остаётся drainable (не деструктивно)
  const d = t.win.__mnemaDrain();
  assert.ok(d.wins["1"], "чанки до stop живы до ack");
});

test("после __mnemaStopAll arm не открывает новое окно", async () => {
  const t = makeCtx();
  armPipeline(t);
  t.win.__mnemaStopAll();
  const winBefore = t.win.__mnemaStatus().win;
  t.win.__mnemaArm();
  assert.equal(t.win.__mnemaStatus().win, winBefore, "окно не открыто");
  assert.equal(t.win.__mnemaStatus().recording, false);
});

test("после __mnemaStopAll revive не оживляет пайплайн", async () => {
  const t = makeCtx();
  armPipeline(t);
  t.win.__mnemaStopAll();
  assert.equal(t.win.__mnemaReviveIfStalled(), false);
  await new Promise((r) => setImmediate(r));
  assert.equal(t.win.__mnemaStatus().win, 1, "новое окно не создано");
  assert.equal(t.win.__mnemaStatus().recording, false);
});

test("новый документ с __mnemaStopped=true рождается остановленным (reload-guard)", () => {
  const t = makeCtx();
  t.win.__mnemaStopped = true;
  const before = t.MediaRecorder.last;
  t.win.__mnemaArm();
  assert.equal(t.MediaRecorder.last, before || undefined, "MediaRecorder не создан");
  assert.equal(t.win.__mnemaStatus().win, 0);
});

test("__mnemaStopAll идемпотентен: повтор не падает и не стопит дважды", async () => {
  // центральная остановка после waitForEnd может повторить уже
  // выполненную (manual_leave/silent_leave) — rec.stop() только один раз
  const t = makeCtx();
  const rec = armPipeline(t);
  let stops = 0;
  const origStop = rec.stop.bind(rec);
  rec.stop = () => { stops++; origStop(); };
  assert.equal(t.win.__mnemaStopAll(), true);
  assert.equal(t.win.__mnemaStopAll(), true);
  assert.equal(stops, 1);
  assert.equal(t.win.__mnemaStatus().ctxState, "closed");
});
