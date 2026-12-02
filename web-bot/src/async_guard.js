// Таймаут для промисов без собственного timeout (Playwright evaluate/close).
// Не отменяет CDP-вызов, но освобождает JS-цикл flush/teardown и слот VNC.
export function withTimeout(promise, ms, label = "operation") {
  if (!Number.isFinite(ms) || ms <= 0) return Promise.resolve(promise);
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error(`${label}: timeout after ${ms} ms`)), ms);
  });
  return Promise.race([promise, deadline]).finally(() => clearTimeout(timer));
}
