// Границы числовых ключей loadConfig (config.js). Запуск: node --test web-bot/test/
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

test("CHUNK_FLUSH_MS=0 — clamp к 500 мс (без молотки по диску)", () => {
  assert.equal(withEnv("CHUNK_FLUSH_MS", "0", loadConfig).chunkFlushMs, 500);
});

test("CHUNK_FLUSH_MS валидный — как есть", () => {
  assert.equal(withEnv("CHUNK_FLUSH_MS", "20000", loadConfig).chunkFlushMs, 20000);
});

test("CHUNK_FLUSH_MS мусор — default 5000", () => {
  assert.equal(withEnv("CHUNK_FLUSH_MS", "abc", loadConfig).chunkFlushMs, 5000);
});

test("BOT_MAX_DURATION_MIN=0 — clamp к 1 мин (сразу обрывать запись нельзя)", () => {
  assert.equal(withEnv("BOT_MAX_DURATION_MIN", "0", loadConfig).maxDurationMin, 1);
});

test("BOT_MAX_DURATION_MIN не задан — default 360", () => {
  assert.equal(
    withEnv("BOT_MAX_DURATION_MIN", undefined, loadConfig).maxDurationMin, 360);
});