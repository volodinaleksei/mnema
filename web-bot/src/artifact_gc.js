// GC старых артефактов web-bot: профили Chromium и скриншоты сбоев.
export function shouldRemoveProfile(name, mtimeMs, nowMs, maxAgeMs) {
  if (!/^(job|headless)-/.test(name)) return false;
  return nowMs - mtimeMs > maxAgeMs;
}

export function shouldRemoveScreenshot(name, mtimeMs, nowMs, maxAgeMs) {
  if (!/^job_\d+.*\.png$/.test(name)) return false;
  return nowMs - mtimeMs > maxAgeMs;
}
