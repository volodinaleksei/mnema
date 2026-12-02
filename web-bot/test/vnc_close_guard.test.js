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
