// Жёсткий лимит длительности встречи (job.duration_max_min). Чистая функция
// без зависимостей (тесты: node --test): recorder считает дедлайн после входа
// и завершает запись при его наступлении.
//
// Семантика:
//   - duration_max_min <= 0 / null / undefined / NaN — лимита нет (null);
//   - дедлайн по длительности = start + duration_max_min минут;
//   - если end_at раньше — приоритет у более раннего лимита (min).
// startMs — начало встречи (job.start_at); если его нет, recorder передаёт
// момент начала записи (joinedAt).
const MIN_MS = 60 * 1000;

export function durationDeadlineMs({ startMs, durationMaxMin, endAtMs }) {
  const duration = Number(durationMaxMin);
  if (!Number.isFinite(duration) || duration <= 0) return null;
  if (!Number.isFinite(startMs)) return null;
  const byDuration = startMs + duration * MIN_MS;
  if (endAtMs === null || endAtMs === undefined) return byDuration;
  const endAt = Number(endAtMs);
  return Number.isFinite(endAt) ? Math.min(byDuration, endAt) : byDuration;
}
