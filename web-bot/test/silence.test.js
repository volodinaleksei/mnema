// Тесты чистого детектора тишины (silence.js). Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { isSoundLevel, decideSilence, shouldAskConfirmEnd,
          shouldAlertSilence, plannedSilenceGateMs } from "../src/silence.js";

const MIN = 60 * 1000;
const GRACE = 30 * MIN;
const SILENCE = 5 * MIN;
const base = (over) => ({
  nowMs: 1_000_000 + GRACE + SILENCE, joinedAtMs: 1_000_000,
  lastSoundTsMs: 1_000_000, levelDb: -70, thresholdDb: -50,
  graceMs: GRACE, silenceMs: SILENCE, ...over,
});

test("звук выше порога — isSoundLevel true", () => {
  assert.equal(isSoundLevel(-30, -50), true);
});

test("звук ровно порогу и ниже — не звук", () => {
  assert.equal(isSoundLevel(-50, -50), false);
  assert.equal(isSoundLevel(-70, -50), false);
});

test("null/undefined/NaN уровень — не звук", () => {
  assert.equal(isSoundLevel(null, -50), false);
  assert.equal(isSoundLevel(undefined, -50), false);
  assert.equal(isSoundLevel(NaN, -50), false);
});

test("во время грейса (звук есть) — ни leave, ни graceDone", () => {
  const d = decideSilence(base({
    nowMs: 1_000_000 + 10 * MIN, lastSoundTsMs: 1_000_000 + 9 * MIN, levelDb: -20,
  }));
  assert.equal(d.graceDone, false);
  assert.equal(d.leave, false);
});

test("грейс 30 мин + тишина 5 мин подряд — leave", () => {
  const joined = 1_000_000;
  const d = decideSilence(base({
    nowMs: joined + GRACE + SILENCE, joinedAtMs: joined,
    lastSoundTsMs: joined + GRACE, levelDb: -80,
  }));
  assert.equal(d.leave, true);
  assert.ok(Math.abs(d.silenceMin - 5) < 1e-9);
});

test("звук сбрасывает таймер: leave false и lastSoundTs = now", () => {
  const joined = 1_000_000;
  const now = joined + GRACE + SILENCE;
  const d = decideSilence(base({ nowMs: now, joinedAtMs: joined, lastSoundTsMs: joined + GRACE, levelDb: -20 }));
  assert.equal(d.sound, true);
  assert.equal(d.leave, false);
  assert.equal(d.lastSoundTs, now);
});

test("до окончания грейса выхода нет, даже при длительной тишине", () => {
  const joined = 1_000_000;
  const d = decideSilence(base({
    nowMs: joined + 29 * MIN, joinedAtMs: joined,
    lastSoundTsMs: joined, levelDb: -90,
  }));
  assert.equal(d.graceDone, false);
  assert.equal(d.leave, false);
});

test("тишина набегает во время грейса, порог по грейсу -> leave сразу", () => {
  const joined = 1_000_000;
  const d = decideSilence(base({
    nowMs: joined + GRACE, joinedAtMs: joined,
    lastSoundTsMs: joined + GRACE - 10 * MIN, levelDb: -90,
  }));
  assert.equal(d.graceDone, true);
  assert.equal(d.leave, true);
});

test("недоступный уровень (null) замораживает таймер: leave false (job 14)", () => {
  const joined = 1_000_000;
  const now = joined + GRACE + SILENCE;
  const d = decideSilence(base({ nowMs: now, joinedAtMs: joined, lastSoundTsMs: joined + GRACE, levelDb: null }));
  assert.equal(d.sound, false);
  assert.equal(d.lastSoundTs, now); // таймер заморожен, а не продолжен
  assert.equal(d.leave, false); // недоступное измерение не голосует за тишину
});

test("регрессия job 14: null-тики не навязывают тишину, сразу после восстановления — не leave", () => {
  const joined = 1_000_000;
  let ts = joined;
  let lastSoundTs = joined;
  // весь час analyser не жил: null-тики every 10 с
  for (let i = 0; i < 60 * 6; i++) {
    ts += 10_000;
    const d = decideSilence(base({ nowMs: ts, joinedAtMs: joined, lastSoundTsMs: lastSoundTs, levelDb: null }));
    lastSoundTs = d.lastSoundTs;
    assert.equal(d.leave, false);
  }
  // измерение восстановилось и первый же тик — тихий: тишина от одного тика, не 60 мин
  ts += 10_000;
  const d = decideSilence(base({ nowMs: ts, joinedAtMs: joined, lastSoundTsMs: lastSoundTs, levelDb: -80 }));
  assert.equal(d.leave, false);
  assert.ok(d.silenceMin < 1);
});

test("подряд измеренные тихие тики после восстановления навязывают тишину — leave", () => {
  const joined = 1_000_000;
  let ts = joined + GRACE;
  let lastSoundTs = ts;
  for (let i = 0; i < 30; i++) { // 30 тиков по 10 с = 5 мин тишины
    ts += 10_000;
    const d = decideSilence(base({ nowMs: ts, joinedAtMs: joined, lastSoundTsMs: lastSoundTs, levelDb: -80 }));
    lastSoundTs = d.lastSoundTs;
    if (i < 29) assert.equal(d.leave, false);
    else assert.equal(d.leave, true);
  }
});

test("граничный случай: ровно silenceMs — leave", () => {
  const joined = 1_000_000;
  const d = decideSilence(base({ nowMs: joined + GRACE + SILENCE, lastSoundTsMs: joined + GRACE }));
  assert.equal(d.leave, true);
});

test("на секунду раньше порога — не leave", () => {
  const joined = 1_000_000;
  const d = decideSilence(base({ nowMs: joined + GRACE + SILENCE - 1, lastSoundTsMs: joined + GRACE }));
  assert.equal(d.leave, false);
});

// --- plannedSilenceGateMs: контрольная точка = середина плановой встречи ---

test("plannedSilenceGateMs: середина интервала start_at..end_at", () => {
  const start = 1_000_000;
  const end = start + 60 * MIN;
  assert.equal(plannedSilenceGateMs({ startMs: start, endAtMs: end }),
               start + 30 * MIN);
});

test("plannedSilenceGateMs: нет start — берём end_at; нет end_at — null", () => {
  assert.equal(plannedSilenceGateMs({ startMs: null, endAtMs: 5000 }), 5000);
  assert.equal(plannedSilenceGateMs({ startMs: 1000, endAtMs: null }), null);
  assert.equal(plannedSilenceGateMs({ startMs: 1000, endAtMs: undefined }), null);
});

test("plannedSilenceGateMs: end_at не позже start_at — fallback на end_at", () => {
  assert.equal(plannedSilenceGateMs({ startMs: 5000, endAtMs: 5000 }), 5000);
  assert.equal(plannedSilenceGateMs({ startMs: 6000, endAtMs: 5000 }), 5000);
});

test("сценарий 12:00-13:00, речь до 12:30: выход по тишине в 12:35", () => {
  const joined = 1_000_000;
  const start = joined, end = joined + 60 * MIN;
  const gate = plannedSilenceGateMs({ startMs: start, endAtMs: end });
  const lastSound = joined + 30 * MIN; // закончили говорить ровно в середине
  const before = decideSilence(base({
    nowMs: lastSound + SILENCE - 1, joinedAtMs: joined, endAtMs: gate,
    lastSoundTsMs: lastSound, levelDb: -80,
  }));
  assert.equal(before.leave, false);
  const at = decideSilence(base({
    nowMs: lastSound + SILENCE, joinedAtMs: joined, endAtMs: gate,
    lastSoundTsMs: lastSound, levelDb: -80,
  }));
  assert.equal(at.leave, true);
});

test("сценарий переработки: звук после середины не даёт выйти", () => {
  const joined = 1_000_000;
  const start = joined, end = joined + 60 * MIN;
  const gate = plannedSilenceGateMs({ startMs: start, endAtMs: end });
  const now = joined + 70 * MIN; // 13:10, уже 10 мин после планового конца
  const d = decideSilence(base({
    nowMs: now, joinedAtMs: joined, endAtMs: gate,
    lastSoundTsMs: now - 10_000, levelDb: -20,
  }));
  assert.equal(d.sound, true);
  assert.equal(d.leave, false);
  assert.equal(d.lastSoundTs, now);
});

// --- endAtMs: активация проверки тишины от контрольной точки (midpoint) ---

test("endAt: до окончания проверка не активна, даже после грейса", () => {
  const joined = 1_000_000;
  const endAt = joined + 2 * GRACE;
  const d = decideSilence(base({
    nowMs: joined + GRACE + SILENCE, joinedAtMs: joined, endAtMs: endAt,
    lastSoundTsMs: joined, levelDb: -90,
  }));
  assert.equal(d.graceDone, false);
  assert.equal(d.leave, false);
});

test("endAt: после окончания и тишине >= silenceMs — leave", () => {
  const joined = 1_000_000;
  const endAt = joined + 10 * MIN;
  const d = decideSilence(base({
    nowMs: endAt + SILENCE, joinedAtMs: joined, endAtMs: endAt,
    lastSoundTsMs: endAt, levelDb: -90,
  }));
  assert.equal(d.graceDone, true);
  assert.equal(d.leave, true);
});

test("endAt: сразу после окончания, но тишине меньше порога — не leave", () => {
  const joined = 1_000_000;
  const endAt = joined + 10 * MIN;
  const d = decideSilence(base({
    nowMs: endAt + MIN, joinedAtMs: joined, endAtMs: endAt,
    lastSoundTsMs: endAt, levelDb: -90,
  }));
  assert.equal(d.graceDone, true);
  assert.equal(d.leave, false);
});

test("endAt: endAt раньше грейса — проверка активна с endAt (грейс не тянется)", () => {
  const joined = 1_000_000;
  const endAt = joined + 5 * MIN; // меньше GRACE
  const d = decideSilence(base({
    nowMs: endAt + SILENCE, joinedAtMs: joined, endAtMs: endAt,
    lastSoundTsMs: endAt, levelDb: -90,
  }));
  assert.equal(d.leave, true);
});

test("endAt null/undefined — падение на grace-режим (обратная совместимость)", () => {
  const joined = 1_000_000;
  const on = decideSilence(base({
    nowMs: joined + GRACE + SILENCE, joinedAtMs: joined, endAtMs: null,
    lastSoundTsMs: joined + GRACE,
  }));
  assert.equal(on.leave, true);
  const early = decideSilence(base({
    nowMs: joined + 10 * MIN, joinedAtMs: joined, endAtMs: undefined,
    lastSoundTsMs: joined,
  }));
  assert.equal(early.leave, false);
});

// --- ранний alert оператору при длительной тишине ---

const ALERT = 10 * MIN;
const alertBase = (over) => ({
  nowMs: 1_000_000 + ALERT, joinedAtMs: 1_000_000, lastSoundTsMs: 1_000_000,
  levelDb: -80, alertMs: ALERT, ...over,
});

test("alert: измеренная тишина ровно alertMs — письмо", () => {
  assert.equal(shouldAlertSilence(alertBase({})), true);
});

test("alert: на секунду раньше порога — без письма", () => {
  assert.equal(shouldAlertSilence(alertBase({ nowMs: 1_000_000 + ALERT - 1 })), false);
});

test("alert: звук после входа сбрасывает отсчёт", () => {
  const joined = 1_000_000;
  assert.equal(shouldAlertSilence(alertBase({
    nowMs: joined + ALERT + 5 * MIN, joinedAtMs: joined,
    lastSoundTsMs: joined + 9 * MIN,
  })), false);
});

test("alert: недоступное измерение (null/NaN) не шлём", () => {
  assert.equal(shouldAlertSilence(alertBase({ levelDb: null })), false);
  assert.equal(shouldAlertSilence(alertBase({ levelDb: NaN })), false);
});

test("alert: долгая prejoin не считается тишиной встречи", () => {
  const joined = 1_000_000;
  assert.equal(shouldAlertSilence(alertBase({
    nowMs: joined + 1 * MIN, joinedAtMs: joined,
    lastSoundTsMs: joined - 20 * MIN,
  })), false);
});

test("alert: повторно не шлём и отключается нулём", () => {
  assert.equal(shouldAlertSilence(alertBase({ alreadyAlerted: true })), false);
  assert.equal(shouldAlertSilence(alertBase({ alertMs: 0 })), false);
  assert.equal(shouldAlertSilence(alertBase({ alertMs: -1 })), false);
});

// --- накопитель пика уровня (между опросами цикла раз в 10 с) ---

import { pushSample, readPeak } from "../src/silence.js";

const empty = () => ({ peak: null, seen: false });

test("pushSample: пустое чтение и пик — пик нового", () => {
  assert.deepEqual(pushSample(empty(), -60), { peak: -60, seen: true });
});

test("pushSample: копит МАКСИМУМ, а не последний", () => {
  let st = pushSample(empty(), -70);
  st = pushSample(st, -30);
  st = pushSample(st, -55);
  assert.deepEqual(st, { peak: -30, seen: true });
});

test("pushSample: null/undefined/NaN ни сбрасывает ни пополняет окно", () => {
  const st = pushSample({ peak: -30, seen: true }, null);
  assert.deepEqual(st, { peak: -30, seen: true });
  assert.deepEqual(pushSample({ peak: -30, seen: true }, undefined),
    { peak: -30, seen: true });
  assert.deepEqual(pushSample({ peak: -30, seen: true }, NaN),
    { peak: -30, seen: true });
});

test("readPeak: пустое окно — null (не путать с тишиной)", () => {
  const { levelDb, next } = readPeak(empty());
  assert.equal(levelDb, null);
  assert.deepEqual(next, empty());
});

test("readPeak: возвращает пик и очищает окно", () => {
  const { levelDb, next } = readPeak({ peak: -33.5, seen: true });
  assert.equal(levelDb, -33.5);
  assert.deepEqual(next, empty());
});

test("пик переживает тик без измерений (нет анализатора/ctx)", () => {
  let st = pushSample(empty(), -40);
  st = pushSample(st, null);
  const { levelDb, next } = readPeak(st);
  assert.equal(levelDb, -40);
  assert.equal(isSoundLevel(levelDb, -50), true);
  assert.deepEqual(next, empty());
});

test("регрессия job 9: фон между фразами на тихах + один тик с речью — пик выше порога", () => {
  let st = empty();
  // 10 с тиков: 99 % — comfort-noise между фразами, единичные тики с речью
  for (let i = 0; i < 99; i++) st = pushSample(st, -65);
  st = pushSample(st, -35); // 1 % тик попал в фразу
  const { levelDb } = readPeak(st);
  assert.equal(isSoundLevel(levelDb, -50), true);
});

// --- shouldAskConfirmEnd: безопасный вопрос оператору после endAt (job 14/15) ---

test("confirmEnd: до планового окончания — не спрашиваем", () => {
  assert.equal(shouldAskConfirmEnd({
    nowMs: 100_000, endAtMs: 200_000, nullStreak: 100, blindMin: 9,
    confirmAskedTs: null,
  }), false);
});

test("confirmEnd: если endAt не задано — не спрашиваем (grace-режим)", () => {
  assert.equal(shouldAskConfirmEnd({
    nowMs: 100_000, endAtMs: null, nullStreak: 100, blindMin: 9,
    confirmAskedTs: null,
  }), false);
});

test("confirmEnd: детектор не слепой — не спрашиваем", () => {
  assert.equal(shouldAskConfirmEnd({
    nowMs: 300_000, endAtMs: 200_000, nullStreak: 8, blindMin: 9,
    confirmAskedTs: null,
  }), false);
});

test("confirmEnd: после endAt и слепой детектор — спрашиваем", () => {
  assert.equal(shouldAskConfirmEnd({
    nowMs: 300_000, endAtMs: 200_000, nullStreak: 9, blindMin: 9,
    confirmAskedTs: null,
  }), true);
});

test("confirmEnd: уже спрашивали — не повторяем", () => {
  assert.equal(shouldAskConfirmEnd({
    nowMs: 300_000, endAtMs: 200_000, nullStreak: 50, blindMin: 9,
    confirmAskedTs: 250_000,
  }), false);
});
