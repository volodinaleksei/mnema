import assert from "node:assert/strict";
import test from "node:test";
import { shouldIgnoreVncClose } from "../src/vnc_guard.js";

test("close для активной записи игнорируется", () => {
  assert.equal(shouldIgnoreVncClose("close", 7, true), true);
});

test("close без записи выполняется", () => {
  assert.equal(shouldIgnoreVncClose("close", 7, false), false);
});

test("open не блокируется", () => {
  assert.equal(shouldIgnoreVncClose("open", 7, true), false);
});

test("setup-команда без job_id не блокируется", () => {
  assert.equal(shouldIgnoreVncClose("close", null, true), false);
});

test("jobMaxLifeMs не меньше 6 часов по умолчанию", async () => {
  const { jobMaxLifeMs, JOB_BASE_MAX_LIFE_MS } = await import("../src/vnc_guard.js");
  assert.ok(jobMaxLifeMs({}) >= JOB_BASE_MAX_LIFE_MS);
  assert.ok(jobMaxLifeMs({ maxDurationMin: 720 }) >= 720 * 60000);
  assert.ok(jobMaxLifeMs({ maxDurationMin: 1440 }) > 24 * 3600000);
});
