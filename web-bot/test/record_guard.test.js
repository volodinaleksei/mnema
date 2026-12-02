// Тесты защиты записи от потери аудио (record_guard.js): идемпотентная
// дописка чанков, revive пайплайна, имена сырых сегментов.
// Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { chunkWritePlan, needsRevive, parseRawSegName, shouldAbortWait, writeAllSync } from "../src/record_guard.js";

test("первый chunk в пустой файл: пишем с начала без нулей", () => {
  assert.deepEqual(chunkWritePlan(0, 0, 10), { zeros: 0, sliceFrom: 0 });
});

test("повторный chunk уже на диске — null (ничего писать не нужно)", () => {
  assert.equal(chunkWritePlan(10, 0, 10), null);
});

test("частичная предыдущая запись: отсекаем head, нулей нет", () => {
  // ENOSPC после 5 байт: при повторе должна записаться только хвост
  assert.deepEqual(chunkWritePlan(5, 0, 10), { zeros: 0, sliceFrom: 5 });
});

test("пропуск между записями — заливка нулями перед chunk", () => {
  assert.deepEqual(chunkWritePlan(10, 15, 10), { zeros: 5, sliceFrom: 0 });
});

test("пропуск с overlap — нули до границы и отсечённый head", () => {
  assert.deepEqual(chunkWritePlan(12, 10, 10), { zeros: 0, sliceFrom: 2 });
});

test("некорректные входные — null (gap нулей и отрицательный offset)", () => {
  assert.equal(chunkWritePlan(0, 0, 0), null);
  assert.equal(chunkWritePlan(0, 0, -5), null);
  assert.equal(chunkWritePlan(0, -1, 10), null);
  assert.equal(chunkWritePlan(0, 0, NaN), null);
});

test("здоровый пайплайн (recording+running) — revive не нужен", () => {
  assert.equal(needsRevive({ armed: true, win: 1, recording: true, ctxState: "running" }), false);
});

test("MediaRecorder умер при вооружённом окне — revive нужен", () => {
  assert.equal(needsRevive({ armed: true, win: 1, recording: false, ctxState: "running" }), true);
});

test("AudioContext заснул — revive нужен (и при recording=true)", () => {
  assert.equal(needsRevive({ armed: true, win: 2, recording: true, ctxState: "suspended" }), true);
  assert.equal(needsRevive({ armed: true, win: 2, recording: false, ctxState: "suspended" }), true);
});

test("не вооружено и не окно — revive не нужен (pre-arm)", () => {
  assert.equal(needsRevive({ armed: false, win: 0, recording: false, ctxState: null }), false);
  assert.equal(needsRevive({ armed: true, win: 0, recording: false, ctxState: "running" }), false);
});

test("closed AudioContext в этом же контексте не разбудится — не ловим", () => {
  assert.equal(needsRevive({ armed: true, win: 1, recording: false, ctxState: "closed" }), false);
});

test("имя сырого сегмента разбирается, прочее — нет", () => {
  assert.deepEqual(parseRawSegName("raw.3_w2.webm"), { n: 3, w: 2 });
  assert.deepEqual(parseRawSegName("raw.0_w1.webm"), { n: 0, w: 1 });
  assert.equal(parseRawSegName("raw.webm"), null);
  assert.equal(parseRawSegName("raw.0_w1.webm.p0.webm"), null);
  assert.equal(parseRawSegName("meeting.wav"), null);
});

test("writeAllSync: полная запись в реальный файл с позиции", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mnema-wa-"));
  const p = path.join(dir, "seg.webm");
  const fd = fs.openSync(p, "w");
  try {
    fs.writeSync(fd, Buffer.from("HEAD"), 0, 4, 0);
    const n = writeAllSync(fd, Buffer.from("0123456789"), 4);
    assert.equal(n, 10);
    assert.equal(fs.readFileSync(p, "utf8"), "HEAD0123456789");
  } finally {
    fs.closeSync(fd);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("writeAllSync: короткие записи дописываются циклом (ENOSPC-edge)", () => {
  // write(2) возвращает max 3 байта за раз — ack не должен обгонять диск
  const calls = [];
  const stub = (fd, buf, off, len, pos) => {
    calls.push({ off, len, pos });
    return Math.min(3, len);
  };
  const n = writeAllSync(7, Buffer.alloc(10), 100, stub);
  assert.equal(n, 10);
  assert.deepEqual(calls, [
    { off: 0, len: 10, pos: 100 },
    { off: 3, len: 7, pos: 103 },
    { off: 6, len: 4, pos: 106 },
    { off: 9, len: 1, pos: 109 },
  ]);
});

test("writeAllSync: нулевой progress — исключение (не бесконечный цикл)", () => {
  assert.throws(() => writeAllSync(7, Buffer.alloc(5), 0, () => 0), /zero progress/);
});

test("writeAllSync: ENOSPC после части — исключение наружу, ack не движется", () => {
  let written = 0;
  const stub = (fd, buf, off, len) => {
    if (written >= 5) { const e = new Error("ENOSPC"); e.code = "ENOSPC"; throw e; }
    const n = Math.min(2, len, 5 - written);
    written += n;
    return n;
  };
  assert.throws(() => writeAllSync(7, Buffer.alloc(10), 0, stub), /ENOSPC/);
  assert.equal(written, 5); // повторный drain допишет хвост с этой же позиции
});

test("shouldAbortWait: ручной stop обрывает ожидание сразу", () => {
  assert.equal(shouldAbortWait(true, 1, 10_000), true);
  assert.equal(shouldAbortWait(false, 1, 10_000), false);
});

test("shouldAbortWait: дедлайн обрывает ожидание", () => {
  assert.equal(shouldAbortWait(false, 10_000, 10_000), true);
  assert.equal(shouldAbortWait(false, 9_999, 10_000), false);
});
