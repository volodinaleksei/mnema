// Защита VNC-команды close от убийства активной записи.
export function shouldIgnoreVncClose(action, jobId, hasRecorder) {
  return action === "close" && jobId != null && hasRecorder === true;
}

export const JOB_BASE_MAX_LIFE_MS = 6 * 3600000;
export const JOB_FINALIZE_BUDGET_MS = 30 * 60000;

export function jobMaxLifeMs(cfg = {}) {
  const durMin = Number(cfg.maxDurationMin) > 0 ? cfg.maxDurationMin : 360;
  const joinMin = Number(cfg.joinDeadlineMin) > 0 ? cfg.joinDeadlineMin : 10;
  return Math.max(JOB_BASE_MAX_LIFE_MS,
                  (durMin + joinMin) * 60000 + JOB_FINALIZE_BUDGET_MS);
}

// Аргументы x11vnc (чистая функция, экспорт для тестов).
// §HT: пароль VNC — в шифрованном rfbauth-файле, не в cmdline.
// Аудит 12.2026 (fail-closed): пароль задан, а rfbauth-файл не записан —
// НЕ стартуем с -nopw (старый код молча оставлял rfb без пароля, причём
// vncExposureWarning, завязанный на cfg.vncPassword, ничего не
// предупреждал); бросаем — старт контейнера упадёт внятной ошибкой.
export function x11vncArgsFor(sess, password, passwordFile) {
  const args = ["-display", `:${sess.displayNum}`, "-forever", "-shared",
    // rfb только на loopback: внешний доступ исключительно через websockify
    "-localhost", "-rfbport", String(sess.rfbPort)];
  if (password) {
    if (!passwordFile) {
      throw new Error("rfbauth-файл пароля VNC недоступен — x11vnc не стартует без пароля");
    }
    args.push("-rfbauth", passwordFile);
  } else {
    args.push("-nopw");
  }
  return args;
}
