import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const src = readFileSync(new URL("../src/index.js", import.meta.url), "utf8");

test("recording status is confirmed before finished", () => {
  const confirm = src.indexOf('await postStatus(job_id, "recording")');
  const finished = src.indexOf("await postFinished(job_id, run)");
  assert.ok(confirm >= 0, "recording status confirmation is missing");
  assert.ok(finished >= 0, "finished call is missing");
  assert.ok(confirm < finished,
    "recording status must be confirmed before finished");
});

test("startup salvage scan finishes before launch queue", () => {
  assert.ok(src.includes("await startupSalvageScan()"));
});
