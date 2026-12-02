// Защита VNC-команды close от убийства активной записи.
export function shouldIgnoreVncClose(action, jobId, hasRecorder) {
  return action === "close" && jobId != null && hasRecorder === true;
}
