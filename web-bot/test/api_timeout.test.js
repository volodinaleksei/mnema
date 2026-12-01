// Таймауты и задержки retry API-запросов (config.js). Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { apiTimeoutMs, metaRetryDelayMs } from "../src/config.js";

test("API_TIMEOUT_MS по умолчанию 15 с", () => {
  assert.equal(apiTimeoutMs({}), 15000);
});

test("API_TIMEOUT_MS задан — принимается", () => {
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "20000" }), 20000);
});

test("API_TIMEOUT_MS меньше низа или мусор — default", () => {
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "1000" }), 15000);
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "abc" }), 15000);
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "" }), 15000);
});

test("metaRetryDelayMs: 1 с, 2 с, stop после 3-й попытки", () => {
  assert.equal(metaRetryDelayMs(0), 1000);
  assert.equal(metaRetryDelayMs(1), 2000);
  assert.equal(metaRetryDelayMs(2), null);
});

test("metaRetryDelayMs total=1 — сразу stop", () => {
  assert.equal(metaRetryDelayMs(0, 1), null);
});