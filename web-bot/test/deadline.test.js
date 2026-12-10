// Тесты жёсткого лимита длительности job.duration_max_min (deadline.js).
// Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { durationDeadlineMs } from "../src/deadline.js";

const MIN = 60 * 1000;
const START = 1_000_000;

test("duration раньше end_at — дедлайн по длительности", () => {
  const d = durationDeadlineMs({
    startMs: START, durationMaxMin: 30, endAtMs: START + 60 * MIN,
  });
  assert.equal(d, START + 30 * MIN);
});

test("end_at раньше duration — приоритет у end_at", () => {
  const d = durationDeadlineMs({
    startMs: START, durationMaxMin: 60, endAtMs: START + 20 * MIN,
  });
  assert.equal(d, START + 20 * MIN);
});

test("duration и end_at равны — общий дедлайн", () => {
  const d = durationDeadlineMs({
    startMs: START, durationMaxMin: 60, endAtMs: START + 60 * MIN,
  });
  assert.equal(d, START + 60 * MIN);
});

test("без end_at — только start + duration", () => {
  const d = durationDeadlineMs({
    startMs: START, durationMaxMin: 15, endAtMs: null,
  });
  assert.equal(d, START + 15 * MIN);
});

test("duration 0/пусто/мусор — лимита нет", () => {
  for (const v of [null, undefined, 0, -5, NaN, "abc", ""]) {
    assert.equal(
      durationDeadlineMs({ startMs: START, durationMaxMin: v, endAtMs: START + MIN }),
      null,
    );
  }
});

test("без start — лимита нет (нельзя посчитать дедлайн)", () => {
  assert.equal(
    durationDeadlineMs({ startMs: null, durationMaxMin: 30, endAtMs: null }),
    null,
  );
});

test("duration числовой строкой принимается", () => {
  const d = durationDeadlineMs({
    startMs: START, durationMaxMin: "45", endAtMs: null,
  });
  assert.equal(d, START + 45 * MIN);
});
