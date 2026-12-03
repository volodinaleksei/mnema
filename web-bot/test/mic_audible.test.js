// Тесты INIT_SCRIPT (recorder.js) без playwright: флаг __mnemaMicAudible
// (не подмешивать бипающий fake-микрофон к каналу участников) и отказ
// __mnemaPlayAnnouncement без микшера (анонс физически не слышен).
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

function makeCtx({ micAudible, withGetUserMedia = true } = {}) {
  class FakeMediaStream {
    constructor(t) { this._t = t || []; }
    getAudioTracks() { return this._t; }
    getVideoTracks() { return []; }
  }
  const sourceCalls = [];
  class FakeAudioContext {
    constructor() { this.state = "running"; }
    resume() { this.state = "running"; return Promise.resolve(); }
    close() { this.state = "closed"; return Promise.resolve(); }
    createMediaStreamDestination() { return { stream: new FakeMediaStream([{}]) }; }
    createMediaStreamSource(stream) {
      sourceCalls.push(stream);
      return { connect() {} };
    }
    createAnalyser() {
      return { fftSize: 2048, connect() {},
        getFloatTimeDomainData(a) { for (let i = 0; i < a.length; i++) a[i] = 0; } };
    }
    decodeAudioData() { return Promise.resolve({ duration: 0.01 }); }
    createGain() {
      return { gain: { setValueAtTime() {}, linearRampToValueAtTime() {} },
        connect() {}, disconnect() {} };
    }
    createBufferSource() {
      return { buffer: null, connect() {}, disconnect() {},
        start() {}, onended: null };
    }
  }
  const audioTrack = { kind: "audio" };
  const sandbox = {
    navigator: { mediaDevices: {} },
    crypto: { randomUUID: () => "doc-1" },
    btoa: (b) => Buffer.from(b, "binary").toString("base64"),
    atob: (s) => Buffer.from(s, "base64").toString("binary"),
    setTimeout: () => 0, clearTimeout: () => {},
    setInterval: () => 0, clearInterval: () => {},
    MediaRecorder: class {
      constructor(stream) { this.stream = stream; this.state = "inactive"; }
      start() { this.state = "recording"; }
      stop() { this.state = "inactive"; }
    },
    AudioContext: FakeAudioContext,
    RTCPeerConnection: class { addEventListener() {} addTrack() {} },
    HTMLMediaElement: class {},
    MediaStream: FakeMediaStream,
  };
  if (withGetUserMedia) {
    sandbox.navigator.mediaDevices.getUserMedia =
      () => Promise.resolve(new FakeMediaStream([audioTrack]));
  }
  vm.createContext(sandbox);
  vm.runInContext("window = globalThis;", sandbox);
  if (micAudible !== undefined)
    vm.runInContext(`window.__mnemaMicAudible = ${micAudible};`, sandbox);
  vm.runInContext(SCRIPT, sandbox);
  return { win: sandbox, sourceCalls, audioTrack };
}

test("__mnemaMicAudible=false: fake-микрофон не подключается к микшу", async () => {
  const t = makeCtx({ micAudible: false });
  const stream = await t.win.navigator.mediaDevices.getUserMedia({ audio: true });
  assert.equal(t.sourceCalls.length, 0, "createMediaStreamSource не вызывается");
  assert.equal(t.win.__mnemaStatus().micMixer, true, "микшер для анонса всё равно есть");
  assert.equal(stream.getAudioTracks().length, 1, "getUserMedia вернул аудиодорожку");
});

test("__mnemaMicAudible=true: fake-микрофон подключается к микшу", async () => {
  const t = makeCtx({ micAudible: true });
  await t.win.navigator.mediaDevices.getUserMedia({ audio: true });
  assert.ok(t.sourceCalls.length > 0, "createMediaStreamSource вызывается");
  assert.equal(t.win.__mnemaStatus().micMixer, true);
});

test("__mnemaPlayAnnouncement без микшера: noMixer и __mnemaAnnPlayed не ставится", async () => {
  const t = makeCtx({ micAudible: true });
  const res = await t.win.__mnemaPlayAnnouncement("AAAA");
  assert.equal(res.played, false);
  assert.equal(res.noMixer, true);
  assert.equal(res.already, false);
  assert.equal(t.win.__mnemaAnnPlayed, false, "флаг проигрывания не выставлен");
  assert.equal(t.win.__mnemaStatus().ctxState, null, "пайплайн не открывался");
});
