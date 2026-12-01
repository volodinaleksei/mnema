// Тесты флага анонса (config.js). Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { boolFlag, isAnnounceEnabled } from "../src/config.js";

test("пустой env — анонс включён по умолчанию", () => {
  assert.equal(isAnnounceEnabled({}), true);
  assert.equal(isAnnounceEnabled({ ANNOUNCE_ENABLED: "" }), true);
});

test("ANNOUNCE_ENABLED=0/false/off/no — выключен", () => {
  for (const v of ["0", "false", "off", "no", "OFF", "False", " 0 "])
    assert.equal(isAnnounceEnabled({ ANNOUNCE_ENABLED: v }), false, v);
});

test("ANNOUNCE_ENABLED=1/true/on/yes — включён", () => {
  for (const v of ["1", "true", "on", "yes", "TRUE"])
    assert.equal(isAnnounceEnabled({ ANNOUNCE_ENABLED: v }), true, v);
});

test("нераспознанное значение — default", () => {
  assert.equal(isAnnounceEnabled({ ANNOUNCE_ENABLED: "mozhet-byt" }), true);
  assert.equal(boolFlag("mozhet-byt", false), false);
});

test("boolFlag без значения даёт default", () => {
  assert.equal(boolFlag(undefined, true), true);
  assert.equal(boolFlag(undefined, false), false);
  assert.equal(boolFlag(null, false), false);
});
