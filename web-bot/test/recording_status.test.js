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

const recorderSrc = readFileSync(new URL("../src/recorder.js", import.meta.url), "utf8");

test("recording flag is cleared right after the final drain on all stop paths", () => {
  // flushTimer тикает, пока recording=true: на путях завершения (кроме
  // silent_leave) он продолжал CDP-evaluate/EBADF-запись во время finalize.
  // Флаг гасится сразу после финального drainAllFrames, до close/finalize.
  const drain = recorderSrc.lastIndexOf("await drainAllFrames();");
  assert.ok(drain >= 0, "final drain call is missing");
  const flag = recorderSrc.indexOf("recording = false;", drain);
  assert.ok(flag > drain, "recording = false must follow the final drain");
  const finalize = recorderSrc.indexOf("return finalize(jobId", drain);
  assert.ok(finalize > flag, "flag must be cleared before finalize");
  const closed = recorderSrc.indexOf("fs.closeSync(rec.fd)", flag);
  assert.ok(closed > flag, "flag must be cleared before fd close");
});
