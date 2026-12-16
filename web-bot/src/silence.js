// Чистый детектор тишины для автовыхода из созвона и раннего алерта
// оператору (без DOM/зависимостей, тесты: node --test). Период проверяется
// циклом waitForEnd; 5 минут — это длительность непрерывной тишины,
// а не частота опроса.
//
// levelDb — последний RMS уровень созвона в dBFS (null = измерение недоступно:
// нет пайплайна/анализатора). Недоступное измерение НЕ голосует ни за звук,
// ни за тишину: таймер тишины ЗАМОРАЖИВАЕТСЯ (регрессия job 14: анализатор
// не жил весь час созвона, null-ы съели "тишину" 66 мин и на endAt бот
// вышел посреди разговора). За "не в зоне" отвечает classifyPage/чанки.

// Накопитель пика уровня между опросами Node (цикл waitForEnd читает раз в
// 10 s, а монометрический снимок RMS за 43 ms почти гарантированно мимо фразы,
// поэтому in-page монитор копит максимум) и сбрасывает его при чтении.
// st = { peak, seen }. Недоступное измерение (null/NaN — нет анализатора,
// AudioContext заснул) помечает окно как неизмеряемое: читатель получит null,
// как и раньше, а накопленный пик не выдаётся как свежий.
// Находится в in-page мониторе (INIT_SCRIPT), но семантика живёт
// здесь: null/NaN-тик не сбрасывает накопленный пик (окно ждёт), а окно
// без единого доступного измерения даёт readPeak -> null (таймер тишины
// не двигается, как и раньше).
export function pushSample(st, levelDb) {
  if (levelDb === null || levelDb === undefined || !Number.isFinite(levelDb)) {
    return st; // тик нерешающий: окно и состояние как есть
  }
  const peak = (st.peak === null || levelDb > st.peak) ? levelDb : st.peak;
  return { peak, seen: true };
}

// Чтение: пик за окно и null, если ни одного доступного измерения не было;
// окно после чтения пусто (следующий читатель увидит только новые тики).
export function readPeak(st) {
  return {
    levelDb: st.seen ? st.peak : null,
    next: { peak: null, seen: false },
  };
}

export function isSoundLevel(levelDb, thresholdDb) {
  if (levelDb === null || levelDb === undefined || !Number.isFinite(levelDb)) return false;
  return levelDb > thresholdDb;
}

// Контрольная точка плановой встречи: середина интервала start_at..end_at.
// После неё тишина >= silenceEndTimeoutMin разрешает автовыход: встреча,
// запланированная 12:00–13:00 и закончившаяся в 12:30, освободит комнату
// в 12:35, но продолжающийся звук/переработка не даст боту выйти.
// Нет start — используем end_at; нет end_at — null (обычный grace-режим).
export function plannedSilenceGateMs({ startMs, endAtMs }) {
  if (endAtMs === null || endAtMs === undefined) return null;
  const end = Number(endAtMs);
  if (!Number.isFinite(end)) return null;
  if (startMs === null || startMs === undefined) return end;
  const start = Number(startMs);
  if (!Number.isFinite(start) || end <= start) return end;
  return start + (end - start) / 2;
}

// Безопасный ручной выход (после теста job 14/15): если плановое окончание
// (endAtMs) уже прошло, но детектор СЛЕПОЙ (ни одного доступного измерения
// за последние nullStreak окон), выход по собственному решению запрещён —
// спрашиваем оператора (письмо с кнопками). true — если спросить ещё не
// спрашивали. Выход после теста только по команде оператора (stop-link).
export function shouldAskConfirmEnd({ nowMs, endAtMs, nullStreak, blindMin,
                                      confirmAskedTs }) {
  if (endAtMs === null || endAtMs === undefined) return false;
  if (nowMs < endAtMs) return false;
  if (nullStreak < blindMin) return false;
  return confirmAskedTs === null || confirmAskedTs === undefined;
}

// Ранний сигнал оператору: измеренная тишина >= alertMs с момента входа
// (или последнего звука) — письмо, чтобы успеть вмешаться, пока встреча
// ещё идёт. Не оповещаем, пока уровень не измеряется (null — слепой
// детектор), и повторно не шлём (alreadyAlerted). alertMs <= 0 — выключено.
export function shouldAlertSilence({ nowMs, joinedAtMs, lastSoundTsMs, levelDb,
                                      alertMs, alreadyAlerted = false }) {
  if (alreadyAlerted) return false;
  const measured = levelDb !== null && levelDb !== undefined && Number.isFinite(levelDb);
  if (!measured) return false;
  if (!Number.isFinite(alertMs) || alertMs <= 0) return false;
  const since = Math.max(
    Number.isFinite(joinedAtMs) ? joinedAtMs : nowMs,
    Number.isFinite(lastSoundTsMs) ? lastSoundTsMs : nowMs);
  return nowMs - Math.min(nowMs, since) >= alertMs;
}

// Возвращает { sound, lastSoundTs, silenceMin, graceDone, leave }.
// leave = прошёл грейс от момента включения записи И звук отсутствует
// непрерывно >= silenceMs. Тишина может набегать во время грейса — тогда
// выход возможен сразу по его окончании.
// endAtMs (optional) — контрольная точка плановой встречи (обычно середина
// start_at..end_at из plannedSilenceGateMs): если задана, проверка тишины
// активируется не по grace от входа, а с этой точки.
export function decideSilence({ nowMs, joinedAtMs, lastSoundTsMs,
                                levelDb, thresholdDb, graceMs, silenceMs,
                                endAtMs }) {
  const measured = levelDb !== null && levelDb !== undefined && Number.isFinite(levelDb);
  const sound = isSoundLevel(levelDb, thresholdDb);
  // тик без измерения замораживает таймер (lastSoundTs = now): тишина
  // набегает только по подряд измеренным тихим тикам (регрессия job 14)
  const lastSoundTs = (sound || !measured) ? nowMs : lastSoundTsMs;
  const silenceMsActual = nowMs - lastSoundTs;
  const graceDone = (endAtMs !== null && endAtMs !== undefined)
    ? nowMs >= endAtMs
    : nowMs - joinedAtMs >= graceMs;
  return {
    sound,
    lastSoundTs,
    silenceMin: silenceMsActual / 60000,
    graceDone,
    leave: measured && graceDone && silenceMsActual >= silenceMs,
  };
}
