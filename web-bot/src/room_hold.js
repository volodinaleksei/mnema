// Решение об удержании бота в комнате после срабатывания автовыхода по
// тишине. Чистая функция (тесты: node --test): ждём следующую встречу той же
// комнаты, только если она уже наступила или начнётся в пределах lookahead,
// и не дольше start_at + grace. Иначе выходим как раньше.
//   - nextStartMs null/NaN — следующей встречи нет;
//   - graceMs <= 0 — удержание выключено (kill-switch);
//   - nextStart в далёком будущем (> now + lookahead) — не держим: обычный
//     плановый запуск успеет поднять отдельного бота;
//   - nextStart уже прошёл (хост опаздывает, job уже failed(room_busy)) —
//     держим до start_at + grace, пока не истечёт окно.
export function roomHoldUntilMs({ nowMs, nextStartMs, lookaheadMs, graceMs }) {
  const now = Number(nowMs);
  const next = Number(nextStartMs);
  if (!Number.isFinite(now) || !Number.isFinite(next)) return null;
  const grace = Number(graceMs);
  if (!Number.isFinite(grace) || grace <= 0) return null;
  const look = Number(lookaheadMs);
  const lookahead = Number.isFinite(look) ? Math.max(0, look) : 0;
  if (next > now + lookahead) return null;
  const until = next + grace;
  return until > now ? until : null;
}
