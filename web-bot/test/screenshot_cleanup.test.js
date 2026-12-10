// Периодическая очистка failure_screenshots (artifact_gc.js).
// Запуск: node --test web-bot/test/
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  sweepFailureScreenshots, startFailureScreenshotCleanup,
  failureScreenshotsDir, SCREENSHOT_MAX_AGE_MS, SCREENSHOT_CLEANUP_INTERVAL_MS,
} from "../src/artifact_gc.js";

const DAY = 24 * 3600 * 1000;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function mkTmpDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mnema-shots-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function touchOld(dir, name, mtimeMs) {
  const p = path.join(dir, name);
  fs.writeFileSync(p, "png");
  const sec = mtimeMs / 1000;
  fs.utimesSync(p, sec, sec);
  return p;
}

test("failureScreenshotsDir строится от dataDir", () => {
  assert.equal(failureScreenshotsDir("/data"), "/data/failure_screenshots");
});

test("sweep удаляет старые скриншоты и сохраняет свежие", (t) => {
  const dir = mkTmpDir(t);
  const now = Date.now();
  const oldShot = touchOld(dir, "job_7_1.png", now - 31 * DAY);
  const freshShot = touchOld(dir, "job_8_1.png", now);
  const oldOther = touchOld(dir, "notes.txt", now - 31 * DAY);

  const { removed, error } = sweepFailureScreenshots(dir, { nowMs: now });

  assert.equal(removed, 1);
  assert.equal(error, null);
  assert.equal(fs.existsSync(oldShot), false);
  assert.equal(fs.existsSync(freshShot), true);
  assert.equal(fs.existsSync(oldOther), true);
});

test("sweep не трогает каталоги с именем скриншота", (t) => {
  const dir = mkTmpDir(t);
  const now = Date.now();
  const sub = path.join(dir, "job_7_dir.png");
  fs.mkdirSync(sub);
  const old = new Date(now - 31 * DAY);
  fs.utimesSync(sub, old, old);

  sweepFailureScreenshots(dir, { nowMs: now });

  assert.equal(fs.existsSync(sub), true);
});

test("sweep на отсутствующем каталоге не бросает (ENOENT — норма)", () => {
  const { removed, error } = sweepFailureScreenshots("/nonexistent/mnema-shots");
  assert.equal(removed, 0);
  assert.equal(error, null);
});

test("ошибка чтения каталога возвращается и логируется, но не бросает", () => {
  const warnings = [];
  const log = { warn: (m) => warnings.push(m), info: () => {} };
  const eacces = Object.assign(new Error("EACCES: permission denied"), { code: "EACCES" });
  const fakeFs = {
    readdirSync() { throw eacces; },
    statSync() { throw new Error("unused"); },
    unlinkSync() { throw new Error("unused"); },
  };

  const { removed, error } = sweepFailureScreenshots("/data/failure_screenshots",
    { fs: fakeFs, log });

  assert.equal(removed, 0);
  assert.equal(error, eacces);
  assert.equal(warnings.length, 1);
});

test("ошибка unlink отдельного файла не прерывает очистку", (t) => {
  const dir = mkTmpDir(t);
  const now = Date.now();
  const oldShot = touchOld(dir, "job_9_1.png", now - 31 * DAY);
  const fakeFs = {
    readdirSync: (...a) => fs.readdirSync(...a),
    statSync: (...a) => fs.statSync(...a),
    unlinkSync() { throw new Error("EBUSY"); },
  };

  const { removed, error } = sweepFailureScreenshots(dir, { nowMs: now, fs: fakeFs });

  assert.equal(removed, 0);
  assert.equal(error, null);
  assert.equal(fs.existsSync(oldShot), true);
});

test("таймер очистки unref — не держит event loop", (t) => {
  const dir = mkTmpDir(t);
  const once = startFailureScreenshotCleanup(dir, { intervalMs: 10000 });
  t.after(() => once.stop());

  assert.equal(once.timer.hasRef(), false);
});

test("таймер периодически удаляет старые скриншоты, свежие оставляет", async (t) => {
  const dir = mkTmpDir(t);
  const oldShot = touchOld(dir, "job_11_1.png", Date.now() - 31 * DAY);
  const freshShot = touchOld(dir, "job_12_1.png", Date.now());
  const handle = startFailureScreenshotCleanup(dir, { intervalMs: 20 });
  t.after(() => handle.stop());

  await sleep(90);

  assert.equal(fs.existsSync(oldShot), false);
  assert.equal(fs.existsSync(freshShot), true);
});

test("stop снимает интервал: после остановки скриншоты не чистятся", async (t) => {
  const dir = mkTmpDir(t);
  const handle = startFailureScreenshotCleanup(dir, { intervalMs: 20 });
  handle.stop();
  const afterStop = touchOld(dir, "job_13_1.png", Date.now() - 31 * DAY);

  await sleep(90);

  assert.equal(fs.existsSync(afterStop), true);
  assert.doesNotThrow(() => handle.stop());
});

test("ошибка ФС в тике не убивает таймер", async (t) => {
  const dir = mkTmpDir(t);
  let calls = 0;
  const errors = [];
  const log = { warn: (m) => errors.push(m), info: () => {}, error: (m) => errors.push(m) };
  const oldShot = touchOld(dir, "job_14_1.png", Date.now() - 31 * DAY);
  const fakeFs = {
    readdirSync(...a) {
      calls += 1;
      if (calls <= 2) throw Object.assign(new Error("EIO"), { code: "EIO" });
      return fs.readdirSync(...a);
    },
    statSync: (...a) => fs.statSync(...a),
    unlinkSync: (...a) => fs.unlinkSync(...a),
  };
  const handle = startFailureScreenshotCleanup(dir, { intervalMs: 15, fs: fakeFs, log });
  t.after(() => handle.stop());

  await sleep(130);

  assert.ok(calls > 2, `тиков должно быть больше двух, было ${calls}`);
  assert.ok(errors.length >= 2);
  assert.equal(fs.existsSync(oldShot), false);
});

test("таймер использует те же retention-константы, что и старт", () => {
  assert.equal(SCREENSHOT_MAX_AGE_MS, 30 * DAY);
  assert.equal(SCREENSHOT_CLEANUP_INTERVAL_MS, DAY);
});
