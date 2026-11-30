// Granitsy chislovykh klyuchey loadConfig (config.js). Zapusk: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { loadConfig } from "../src/config.js";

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

test("CHUNK_FLUSH_MS=0 — clamp k 500 ms (bez molotki po disku)", () => {
  assert.equal(withEnv("CHUNK_FLUSH_MS", "0", loadConfig).chunkFlushMs, 500);
});

test("CHUNK_FLUSH_MS validnyy — kak yest'", () => {
  assert.equal(withEnv("CHUNK_FLUSH_MS", "20000", loadConfig).chunkFlushMs, 20000);
});

test("CHUNK_FLUSH_MS musor — default 5000", () => {
  assert.equal(withEnv("CHUNK_FLUSH_MS", "abc", loadConfig).chunkFlushMs, 5000);
});

test("BOT_MAX_DURATION_MIN=0 — clamp k 1 min (srazu uryvat' zapis' nel'zya)", () => {
  assert.equal(withEnv("BOT_MAX_DURATION_MIN", "0", loadConfig).maxDurationMin, 1);
});

test("BOT_MAX_DURATION_MIN ne zadan — default 360", () => {
  assert.equal(
    withEnv("BOT_MAX_DURATION_MIN", undefined, loadConfig).maxDurationMin, 360);
});