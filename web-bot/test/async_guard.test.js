import assert from "node:assert/strict";
import test from "node:test";
import { withTimeout } from "../src/async_guard.js";

test("withTimeout returns a fast result", async () => {
  assert.equal(await withTimeout(Promise.resolve(42), 1000), 42);
});

test("withTimeout rejects a hung promise", async () => {
  await assert.rejects(
    withTimeout(new Promise(() => {}), 20, "evaluate"),
    /evaluate: timeout/);
});

test("withTimeout passes through an early rejection", async () => {
  await assert.rejects(
    withTimeout(Promise.reject(new Error("boom")), 1000),
    /boom/);
});
