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
