// GC старых артефактов web-bot: профили Chromium и скриншоты сбоев.
import fsDefault from "node:fs";
import path from "node:path";

// Скриншоты сбоев живут 30 дней, чистятся и на старте, и периодически:
// долгоживущий процесс иначе копит их бесконечно (диск конечен).
export const SCREENSHOT_MAX_AGE_MS = 30 * 24 * 3600 * 1000;
export const SCREENSHOT_CLEANUP_INTERVAL_MS = 24 * 3600 * 1000;

export function shouldRemoveProfile(name, mtimeMs, nowMs, maxAgeMs) {
  if (!/^(job|headless)-/.test(name)) return false;
  return nowMs - mtimeMs > maxAgeMs;
}

export function shouldRemoveScreenshot(name, mtimeMs, nowMs, maxAgeMs) {
  if (!/^job_\d+.*\.png$/.test(name)) return false;
  return nowMs - mtimeMs > maxAgeMs;
}

export function failureScreenshotsDir(dataDir) {
  return path.join(dataDir, "failure_screenshots");
}

// Общая очистка каталога скриншотов (её зовут и старт, и таймер).
// GC — фоновая задача: ошибки ФС не пробрасываем, иначе недоступный каталог
// (права, I/O) уронил бы web-bot. Возвращаем {removed, error} для логов/тестов.
export function sweepFailureScreenshots(dir, opts = {}) {
  const {
    nowMs = Date.now(),
    maxAgeMs = SCREENSHOT_MAX_AGE_MS,
    fs = fsDefault,
    log = null,
  } = opts;
  let removed = 0;
  try {
    for (const name of fs.readdirSync(dir)) {
      const p = path.join(dir, name);
      let st;
      try { st = fs.statSync(p); } catch { continue; }
      if (!st.isFile()) continue;
      if (!shouldRemoveScreenshot(name, st.mtimeMs, nowMs, maxAgeMs)) continue;
      try { fs.unlinkSync(p); removed += 1; } catch { /* занят/нет прав — не критично */ }
    }
  } catch (e) {
    // каталога ещё нет (ENOENT) — это норма, остальное логируем
    const benign = e && e.code === "ENOENT";
    if (!benign) log?.warn?.(`screenshot GC: ${e.message}`);
    return { removed: 0, error: benign ? null : e };
  }
  if (removed) log?.info?.(`screenshot GC: removed ${removed} stale screenshots`);
  return { removed, error: null };
}

// Периодическая очистка во время работы. unref() обязателен: таймер не должен
// держать event loop и мешать выходу процесса. stop() снимает интервал.
export function startFailureScreenshotCleanup(dir, opts = {}) {
  const {
    intervalMs = SCREENSHOT_CLEANUP_INTERVAL_MS,
    maxAgeMs = SCREENSHOT_MAX_AGE_MS,
    fs = fsDefault,
    log = null,
    setIntervalFn = setInterval,
    clearIntervalFn = clearInterval,
  } = opts;
  const tick = () => {
    try {
      sweepFailureScreenshots(dir, { maxAgeMs, fs, log });
    } catch (e) {
      // страховка на случай неожиданного throw — таймер должен жить дальше
      log?.error?.(`screenshot GC: ${e.message}`);
    }
  };
  const timer = setIntervalFn(tick, intervalMs);
  if (typeof timer?.unref === "function") timer.unref();
  return {
    timer,
    tick,
    stop() { clearIntervalFn(timer); },
  };
}

// Аудит 12.2026: при повторном прогоне того же job (failed→processing)
// сырые сегменты прошлого прогона остались в каталоге: новый прогон нумерует
// окна с 0 и затрёт только raw.0..k, хвост подхватил бы salvage/сверка —
// чистим raw.<n>_w<W>.webm до начала записи (итоговый raw.webm не трогаем).
export function clearPreviousRaw(jobDir) {
  const removed = [];
  let names;
  try {
    names = fsDefault.readdirSync(jobDir);
  } catch {
    return removed; // нет каталога — пустой список
  }
  for (const name of names) {
    if (!/^raw\.\d+_w\d+\.webm$/.test(name)) continue;
    try {
      fsDefault.rmSync(path.join(jobDir, name), { force: true });
      removed.push(name);
    } catch { /* занят/нет прав — не роняем старт записи */ }
  }
  return removed;
}
