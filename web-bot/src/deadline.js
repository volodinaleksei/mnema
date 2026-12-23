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

// Дедлайн входа в meeting (waiting room/prejoin/captcha): JOIN_DEADLINE_MIN
// считается от запуска web-bot, как и написано в registry. Раньше из окна
// вычитали BOT_PREJOIN_SECONDS, и при prejoin 7 мин/дедлайне 15 мин бот
// переставал ждать уже через 8 мин после запуска (start_at + 1 мин):
// опоздание ведущего на пару минут роняло встречу. Теперь окно — полные
// JOIN_DEADLINE_MIN от старта задачи (start_at + 8 мин при prejoin 7 мин).
export function joinDeadlineMs({ nowMs, joinDeadlineMin }) {
  const now = Number(nowMs);
  if (!Number.isFinite(now)) return 0;
  const minutes = Number(joinDeadlineMin);
  if (!Number.isFinite(minutes) || minutes <= 0) return now;
  return now + minutes * MIN_MS;
}
