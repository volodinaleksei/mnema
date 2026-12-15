// Тесты значения BOT_PREJOIN_SECONDS (config.js). Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { loadConfig } from "../src/config.js";

test("BOT_PREJOIN_SECONDS не задан — 420 с (7 мин) по умолчанию", () => {
  const saved = process.env.BOT_PREJOIN_SECONDS;
  delete process.env.BOT_PREJOIN_SECONDS;
  try {
    assert.equal(loadConfig().prejoinSeconds, 420);
  } finally {
    if (saved !== undefined) process.env.BOT_PREJOIN_SECONDS = saved;
  }
});

test("BOT_PREJOIN_SECONDS из env перебивает default", () => {
  const saved = process.env.BOT_PREJOIN_SECONDS;
  process.env.BOT_PREJOIN_SECONDS = "600";
  try {
    assert.equal(loadConfig().prejoinSeconds, 600);
  } finally {
    if (saved !== undefined) process.env.BOT_PREJOIN_SECONDS = saved;
    else delete process.env.BOT_PREJOIN_SECONDS;
  }
});

test("BOT_PREJOIN_SECONDS нераспознанное — default 420", () => {
  const saved = process.env.BOT_PREJOIN_SECONDS;
  process.env.BOT_PREJOIN_SECONDS = "ne-chislo";
  try {
    assert.equal(loadConfig().prejoinSeconds, 420);
  } finally {
    if (saved !== undefined) process.env.BOT_PREJOIN_SECONDS = saved;
    else delete process.env.BOT_PREJOIN_SECONDS;
  }
});

test("JOIN_DEADLINE_MIN не задан — 15 мин по умолчанию", () => {
  const saved = process.env.JOIN_DEADLINE_MIN;
  delete process.env.JOIN_DEADLINE_MIN;
  try {
    assert.equal(loadConfig().joinDeadlineMin, 15);
  } finally {
    if (saved !== undefined) process.env.JOIN_DEADLINE_MIN = saved;
  }
});
