import assert from "node:assert/strict";
import test from "node:test";
import { shouldRemoveProfile, shouldRemoveScreenshot }
  from "../src/artifact_gc.js";

const DAY = 24 * 3600 * 1000;

test("старый профиль job/headless удаляется", () => {
  assert.equal(shouldRemoveProfile("job-7", 1000, 1000 + DAY + 1, DAY), true);
  assert.equal(shouldRemoveProfile("headless-7", 1000, 1000 + DAY + 1, DAY), true);
});

test("свежий профиль и setup не трогаются", () => {
  assert.equal(shouldRemoveProfile("job-7", 1000, 1000 + DAY - 1, DAY), false);
  assert.equal(shouldRemoveProfile("setup", 1000, 1000 + DAY + 1, DAY), false);
});

test("старый скриншот сбоя удаляется, свежий — нет", () => {
  const old = 1000, now = 1000 + 31 * DAY;
  assert.equal(shouldRemoveScreenshot("job_7_1.png", old, now, 30 * DAY), true);
  assert.equal(shouldRemoveScreenshot("job_7_1.png", now, now, 30 * DAY), false);
});

// ---- clearPreviousRaw (аудит 12.2026) --------------------------------------
import { clearPreviousRaw } from "../src/artifact_gc.js";
import { mkdtempSync, writeFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join as jn } from "node:path";

test("clearPreviousRaw удаляет сырые сегменты прошлого прогона", () => {
  const dir = mkdtempSync(jn(tmpdir(), "mnema-raw-"));
  for (const n of ["raw.0_w0.webm", "raw.1_w0.webm", "raw.webm",
                   "meeting.wav", "raw.not-a-num_w1.webm"]) {
    writeFileSync(jn(dir, n), "x");
  }
  const removed = clearPreviousRaw(dir);
  assert.deepEqual(removed.sort(), ["raw.0_w0.webm", "raw.1_w0.webm"]);
  assert.ok(existsSync(jn(dir, "raw.webm")));      // итоговый не трогаем
  assert.ok(existsSync(jn(dir, "meeting.wav")));
  assert.ok(existsSync(jn(dir, "raw.not-a-num_w1.webm")));
  assert.ok(!existsSync(jn(dir, "raw.0_w0.webm")));
});

test("clearPreviousRaw на отсутствующий каталог — пустой список без падения", () => {
  assert.deepEqual(clearPreviousRaw("/nonexistent-mnema-dir-42"), []);
});
