// Тесты решения об удержании бота в комнате (room_hold.js) и env-границ.
import { test } from "node:test";
import assert from "node:assert/strict";
import { roomHoldUntilMs } from "../src/room_hold.js";
import { loadConfig } from "../src/config.js";

const MIN = 60 * 1000;
const NOW = 1_000_000_000;
const base = (over) => ({
  nowMs: NOW, nextStartMs: NOW + 5 * MIN,
  lookaheadMs: 30 * MIN, graceMs: 15 * MIN, ...over,
});

function withEnv(name, value, fn) {
  const saved = process.env[name];
  if (value === undefined) delete process.env[name];
  else process.env[name] = value;
  try {
    return fn();
  } finally {
    if (saved === undefined) delete process.env[name];
    else process.env[name] = saved;
  }
}

test("следующая встреча в пределах окна — держим до start_at + grace", () => {
  const until = roomHoldUntilMs(base({ nextStartMs: NOW + 5 * MIN }));
  assert.equal(until, NOW + 20 * MIN);
});

test("следующая встреча уже наступила — держим до её start_at + grace", () => {
  const until = roomHoldUntilMs(base({
    nowMs: NOW + 5 * MIN, nextStartMs: NOW,
  }));
  assert.equal(until, NOW + 15 * MIN);
});

test("следующая встреча далеко за lookahead — не держим", () => {
  assert.equal(roomHoldUntilMs(base({
    nextStartMs: NOW + 31 * MIN,
  })), null);
});

test("граница lookahead: ровно next + lookahead — держим", () => {
  const until = roomHoldUntilMs(base({
    nextStartMs: NOW + 30 * MIN,
  }));
  assert.equal(until, NOW + 45 * MIN);
});

test("окно удержания истекло (next_start + grace <= now) — не держим", () => {
  assert.equal(roomHoldUntilMs(base({
    nowMs: NOW + 20 * MIN, nextStartMs: NOW + 5 * MIN,
  })), null);
});

test("grace=0 отключает удержание (kill-switch)", () => {
  assert.equal(roomHoldUntilMs(base({ graceMs: 0 })), null);
});

test("отрицательный/нечисловой grace — не держим", () => {
  assert.equal(roomHoldUntilMs(base({ graceMs: -1000 })), null);
  assert.equal(roomHoldUntilMs(base({ graceMs: NaN })), null);
});

test("нет следующей встречи (null/NaN) — не держим", () => {
  assert.equal(roomHoldUntilMs(base({ nextStartMs: null })), null);
  assert.equal(roomHoldUntilMs(base({ nextStartMs: undefined })), null);
  assert.equal(roomHoldUntilMs(base({ nextStartMs: NaN })), null);
});

test("невалидный lookahead трактуется как 0 (держим только уже наступившую)", () => {
  assert.equal(roomHoldUntilMs(base({
    nextStartMs: NOW + MIN, lookaheadMs: NaN,
  })), null);
  assert.equal(roomHoldUntilMs(base({
    nextStartMs: NOW, lookaheadMs: NaN,
  })), NOW + 15 * MIN);
});

test("сценарий со скриншота: 30-мин разрыв до следующей встречи удерживается", () => {
  // после 15:30 тишина сработает ~15:35, следующая в 16:00 — 25 мин <= 30
  const until = roomHoldUntilMs({
    nowMs: 15 * 60 * MIN + 35 * MIN, nextStartMs: 16 * 60 * MIN,
    lookaheadMs: 30 * MIN, graceMs: 15 * MIN,
  });
  assert.equal(until, 16 * 60 * MIN + 15 * MIN);
});

test("большой разрыв (> lookahead) не удерживаем — следующий job стартует сам", () => {
  const until = roomHoldUntilMs({
    nowMs: 15 * 60 * MIN + 35 * MIN, nextStartMs: 17 * 60 * MIN,
    lookaheadMs: 30 * MIN, graceMs: 15 * MIN,
  });
  assert.equal(until, null);
});

test("config: ROOM_HOLD_* defaults 30/15", () => {
  assert.equal(withEnv("ROOM_HOLD_LOOKAHEAD_MIN", undefined, loadConfig)
    .roomHoldLookaheadMin, 30);
  assert.equal(withEnv("ROOM_HOLD_GRACE_MIN", undefined, loadConfig)
    .roomHoldGraceMin, 15);
});

test("config: ROOM_HOLD_* читаются из env", () => {
  const cfg = withEnv("ROOM_HOLD_LOOKAHEAD_MIN", "10", () =>
    withEnv("ROOM_HOLD_GRACE_MIN", "5", loadConfig));
  assert.equal(cfg.roomHoldLookaheadMin, 10);
  assert.equal(cfg.roomHoldGraceMin, 5);
});

test("config: отрицательные ROOM_HOLD_* клампятся к 0 (выкл)", () => {
  const cfg = withEnv("ROOM_HOLD_LOOKAHEAD_MIN", "-5", () =>
    withEnv("ROOM_HOLD_GRACE_MIN", "-5", loadConfig));
  assert.equal(cfg.roomHoldLookaheadMin, 0);
  assert.equal(cfg.roomHoldGraceMin, 0);
});
