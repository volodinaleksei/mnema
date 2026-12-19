// P2-7: подтверждение статуса `launching` перед стартом браузера.
//
// Раньше POST /api/jobs/{id}/status (launching) делался одной попыткой
// apiPost (внутри 5 сетевых retry) и при сбое задача просто пропускалась:
// статус в БД оставался launching, браузер не запускался, встреча терялась,
// а api-watchdog через LAUNCHING_STALL_MIN (30) лишь помечал её
// failed(launch_timeout). То есть короткий сбой API (рестарт контейнера,
// 502 от прокси, таймаут) стоил всей встречи.
//
// Теперь намерение не теряется: пока не истекло окно встречи, статус
// повторяется с backoff. Повтор безопасен — POST /status идемпотентен:
// если первый запрос всё же дошёл, API ответит 200 already (статус уже
// launching), и запись начнётся. Окно (15 мин) сознательно меньше
// LAUNCHING_STALL_MIN=30, чтобы решение о провале принимал web-bot, а
// watchdog остался последним рубежом.

// Суммарное окно повторов подтверждения запуска.
export const LAUNCH_RETRY_WINDOW_MS = 15 * 60 * 1000;

// Задержки между попытками (5 с, 15 с, 45 с, 2 мин, далее каждые 5 мин).
export const LAUNCH_RETRY_DELAYS_MS = [5000, 15000, 45000, 120000, 300000];

// Задержка перед повтором номер attempt (0-based); дальше — последняя.
export function launchRetryDelayMs(attempt, delays = LAUNCH_RETRY_DELAYS_MS) {
  if (!Array.isArray(delays) || delays.length === 0) return 0;
  const i = Math.max(0, Math.floor(Number(attempt) || 0));
  return i < delays.length ? delays[i] : delays[delays.length - 1];
}

// Стоит ли повторять запрос статуса (apiPost вернул ok=false):
//   0            — сеть/таймаут (5 сетевых retry внутри apiPost исчерпаны),
//   408/429/5xx  — сервер временно не может (перезапуск, перегрузка),
//   прочие 4xx   — решение API (отмена, недопустимый переход, нет задачи):
//                  повтор ничего не изменит и лишь задержит разбор.
// Нет числового статуса — считаем транспортом (повтор безвреден).
export function isRetryableLaunchStatus(status) {
  if (!Number.isFinite(status)) return true;
  return status === 0 || status === 408 || status === 429 || status >= 500;
}

// Текст причины отказа запуска для события/письма оператору.
export function launchGiveUpDetail(result) {
  const minutes = Math.max(1, Math.round((result?.windowMs || 0) / 60000));
  const attempts = result?.attempts ?? 0;
  const err = result?.text ? `, последняя ошибка: ${result.text}` : "";
  const status = result?.status ? `HTTP ${result.status}` : "нет ответа";
  return `запуск не подтверждён за ${minutes} мин ` +
    `(${attempts} попыток, ${status}${err})`;
}

function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Пауза, прерываемая стопом/дрейном: SIGTERM и ручная отмена не должны
// ждать конца backoff (drain в index.js ограничен 25 с).
async function waitUnlessCancelled({ sleep, ms, isCancelled, stepMs }) {
  let left = ms;
  while (left > 0) {
    if (isCancelled()) return false;
    const chunk = Math.max(1, Math.min(left, stepMs));
    await sleep(chunk);
    left -= chunk;
  }
  return !isCancelled();
}

// Пытается подтвердить launching. Возвращает:
//   {ok: true, attempts}
//   {ok: false, terminal: true, status, text, attempts}  — API отказал (4xx):
//       повторять нельзя (отмена/недопустимый переход/нет задачи);
//   {ok: false, cancelled: true, ...}                    — пришёл stop/дрейн;
//   {ok: false, exhausted: true, status, text, attempts, windowMs} — окно
//       повторов вышло: вызывающий обязан просигналить оператору.
export async function confirmLaunch({
  jobId,
  postStatus,
  onRetry = () => {},
  isCancelled = () => false,
  now = Date.now,
  sleep = defaultSleep,
  windowMs = LAUNCH_RETRY_WINDOW_MS,
  delays = LAUNCH_RETRY_DELAYS_MS,
  stopCheckMs = 1000,
}) {
  const startedAt = now();
  let attempts = 0;
  let last = { ok: false, status: 0, text: "" };
  for (;;) {
    // stop/дрейн до первой попытки: не отправляем launching вовсе (иначе
    // job переходит в launching, и вызывающий запускает браузер зря)
    if (isCancelled()) {
      return { ok: false, cancelled: true, status: last.status,
               text: last.text, attempts };
    }
    attempts += 1;
    last = await postStatus(jobId, "launching", null, null, 1);
    if (last && last.ok) return { ok: true, attempts };
    const status = Number.isFinite(last?.status) ? last.status : 0;
    const text = last?.text || "";
    if (!isRetryableLaunchStatus(status)) {
      return { ok: false, terminal: true, status, text, attempts };
    }
    const remaining = windowMs - (now() - startedAt);
    if (remaining <= 0) {
      return { ok: false, exhausted: true, status, text, attempts, windowMs };
    }
    // Нижняя граница 1 с: нулевая задержка (кривое расписание) = hot loop.
    const delayMs = Math.max(1000,
      Math.min(launchRetryDelayMs(attempts - 1, delays), remaining));
    onRetry({ attempt: attempts, delayMs, status, text, windowMs });
    const waited = await waitUnlessCancelled({
      sleep, ms: delayMs, isCancelled, stepMs: stopCheckMs,
    });
    if (!waited) {
      return { ok: false, cancelled: true, status, text, attempts };
    }
  }
}
