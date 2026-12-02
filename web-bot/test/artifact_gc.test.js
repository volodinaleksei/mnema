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
