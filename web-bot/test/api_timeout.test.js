// Taymauty i zaderzhki retrya API-zaprosov (config.js). Zapusk: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { apiTimeoutMs, metaRetryDelayMs } from "../src/config.js";

test("API_TIMEOUT_MS po umolchaniyu 15 s", () => {
  assert.equal(apiTimeoutMs({}), 15000);
});

test("API_TIMEOUT_MS zadann — priymaetsya", () => {
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "20000" }), 20000);
});

test("API_TIMEOUT_MS menshe niza ili musor — default", () => {
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "1000" }), 15000);
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "abc" }), 15000);
  assert.equal(apiTimeoutMs({ API_TIMEOUT_MS: "" }), 15000);
});

test("metaRetryDelayMs: 1 s, 2 s, stop posle 3-ey popytki", () => {
  assert.equal(metaRetryDelayMs(0), 1000);
  assert.equal(metaRetryDelayMs(1), 2000);
  assert.equal(metaRetryDelayMs(2), null);
});

test("metaRetryDelayMs total=1 — srazu stop", () => {
  assert.equal(metaRetryDelayMs(0, 1), null);
});