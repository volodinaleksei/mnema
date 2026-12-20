// Тесты чистых функций календаря даты/времени (mnema/api/static/dtp.js).
// Запуск: node --test tests/js/
const test = require('node:test');
const assert = require('node:assert');
const dtp = require('../../mnema/api/static/dtp.js');

test('parse: разбирает YYYY-MM-DDTHH:MM и отбрасывает мусор', () => {
  assert.deepStrictEqual(dtp.parse('2026-12-02T14:05'),
    {y: 2026, mo: 11, d: 2, h: 14, mi: 5});
  assert.strictEqual(dtp.parse(''), null);
  assert.strictEqual(dtp.parse('не дата'), null);
  assert.strictEqual(dtp.parse('2026-13-02T14:05'), null); // месяца 13 нет
  assert.strictEqual(dtp.parse('2026-12-02T14:05:00'), null); // секунды не ждём
});

test('fmt: обратим к parse, с ведущими нулями', () => {
  assert.strictEqual(dtp.fmt({y: 2026, mo: 11, d: 2, h: 14, mi: 5}),
    '2026-12-02T14:05');
  const t = dtp.parse('2026-01-05T08:00');
  assert.strictEqual(dtp.fmt(t), '2026-01-05T08:00');
});

test('snapMin: к ближайшим 5 минутам с переносом суток', () => {
  assert.strictEqual(dtp.fmt(dtp.snapMin(dtp.parse('2026-12-02T14:02'))),
    '2026-12-02T14:00');
  assert.strictEqual(dtp.fmt(dtp.snapMin(dtp.parse('2026-12-02T14:03'))),
    '2026-12-02T14:05');
  assert.strictEqual(dtp.fmt(dtp.snapMin(dtp.parse('2026-12-02T23:58'))),
    '2026-12-03T00:00');
});

test('ceilMin: вверх до 5 минут — дефолт «сейчас» не в прошлом', () => {
  assert.strictEqual(dtp.fmt(dtp.ceilMin(dtp.parse('2026-12-02T14:00'))),
    '2026-12-02T14:00');
  assert.strictEqual(dtp.fmt(dtp.ceilMin(dtp.parse('2026-12-02T14:01'))),
    '2026-12-02T14:05');
  assert.strictEqual(dtp.fmt(dtp.ceilMin(dtp.parse('2026-12-02T23:56'))),
    '2026-12-03T00:00');
});

test('addMin: прибавление минут переносит часы и дни', () => {
  assert.strictEqual(dtp.fmt(dtp.addMin(dtp.parse('2026-12-02T14:50'), 30)),
    '2026-12-02T15:20');
  assert.strictEqual(dtp.fmt(dtp.addMin(dtp.parse('2026-12-02T23:50'), 30)),
    '2026-12-03T00:20');
});

test('cmpDT: сравнение с точностью до минуты, в т.ч. через дни', () => {
  const a = dtp.parse('2026-12-02T14:00');
  assert.strictEqual(dtp.cmpDT(a, dtp.parse('2026-12-02T14:05')), -1);
  assert.strictEqual(dtp.cmpDT(a, dtp.parse('2026-12-02T14:00')), 0);
  assert.strictEqual(dtp.cmpDT(a, dtp.parse('2026-12-01T23:59')), 1);
  assert.strictEqual(dtp.cmpDT(a, dtp.parse('2027-01-01T00:00')), -1);
});

test('endBump: пустой/ранний/равный конец → начало+30; валидный — не трогаем', () => {
  const s = dtp.parse('2026-12-02T14:00');
  assert.strictEqual(dtp.fmt(dtp.endBump(s, null, 30)), '2026-12-02T14:30');
  assert.strictEqual(dtp.fmt(dtp.endBump(s, dtp.parse('2026-12-02T13:00'), 30)),
    '2026-12-02T14:30'); // конец стал раньше начала — поправили
  assert.strictEqual(dtp.fmt(dtp.endBump(s, dtp.parse('2026-12-02T14:00'), 30)),
    '2026-12-02T14:30'); // конец == началу — тоже поправили
  assert.strictEqual(dtp.endBump(s, dtp.parse('2026-12-02T15:00'), 30), null);
});

test('dayDisabled: для окончания дни до начала закрыты, после — открыты', () => {
  const start = dtp.parse('2026-12-02T09:00');
  assert.strictEqual(dtp.dayDisabled(dtp.parse('2026-12-01T10:00'), start, null), true);
  assert.strictEqual(dtp.dayDisabled(dtp.parse('2026-12-02T10:00'), start, null), false);
  assert.strictEqual(dtp.dayDisabled(dtp.parse('2026-12-05T10:00'), start, null), false);
  // без пары ничего не заблокировано; симметрично — верхняя граница
  assert.strictEqual(dtp.dayDisabled(dtp.parse('2020-01-01T00:00'), null, null), false);
  assert.strictEqual(dtp.dayDisabled(dtp.parse('2026-12-03T00:00'), null, start), true);
  assert.strictEqual(dtp.dayDisabled(dtp.parse('2026-12-01T00:00'), null, start), false);
});

test('optDisabled: время до начала закрыто только в тот же день', () => {
  const start = dtp.parse('2026-12-02T09:30');
  const day = dtp.parse('2026-12-02T00:00');
  assert.strictEqual(dtp.optDisabled(9, 0, day, start, null), true);   // 09:00 < 09:30
  assert.strictEqual(dtp.optDisabled(9, 30, day, start, null), false); // ровно начало
  assert.strictEqual(dtp.optDisabled(9, 35, day, start, null), false);
  assert.strictEqual(dtp.optDisabled(8, 55, day, start, null), true);
  // другой день: день сам заблокирован в календаре, время не ограничиваем сверх
  assert.strictEqual(dtp.optDisabled(9, 0, dtp.parse('2026-12-03T00:00'), start, null), false);
  // верхняя граница: время после конца закрыто
  const end = dtp.parse('2026-12-02T18:00');
  assert.strictEqual(dtp.optDisabled(18, 5, day, null, end), true);
  assert.strictEqual(dtp.optDisabled(17, 55, day, null, end), false);
});

test('optHourDisabled: часы вне дня пары открыты, до начала/после конца — закрыты', () => {
  const start = dtp.parse('2026-12-02T09:30');
  const day = dtp.parse('2026-12-02T00:00');
  assert.strictEqual(dtp.optHourDisabled(8, day, start, null), true);
  assert.strictEqual(dtp.optHourDisabled(9, day, start, null), false); // минуты уточнят
  assert.strictEqual(dtp.optHourDisabled(10, day, start, null), false);
  assert.strictEqual(dtp.optHourDisabled(10, dtp.parse('2026-12-05T00:00'), start, null), false);
});

test('toDraft: из Date в черновик, дефолт пустого поля — сейчас вверх до 5', () => {
  const now = new Date(2026, 11, 2, 14, 3);
  const draft = dtp.ceilMin(dtp.toDraft(now));
  assert.strictEqual(dtp.fmt(draft), '2026-12-02T14:05');
  // прошлое остаётся доступным: календарь не ограничивает нижнюю границу
  assert.strictEqual(dtp.dayDisabled(dtp.parse('2020-01-01T00:00'), null, null), false);
});

test('pad: две цифры', () => {
  assert.strictEqual(dtp.pad(5), '05');
  assert.strictEqual(dtp.pad(55), '55');
});

test('colScrollTop: при открытии выбранный пункт центрируется', () => {
  // 15-й час (индекс 15) далеко ниже видимой области, высота пункта 28, окно 208
  const delta = 15 * 28;
  const top = dtp.colScrollTop(0, delta, 28, 208, 24 * 28 - 208, true);
  assert.strictEqual(top, delta - (208 - 28) / 2);
});

test('colScrollTop: центр не выходит за границы списка', () => {
  // первый пункт: центрировать некуда — остаёмся в 0
  assert.strictEqual(dtp.colScrollTop(0, 0, 28, 208, 400, true), 0);
  // последний пункт: ограничены максимальной прокруткой
  assert.strictEqual(dtp.colScrollTop(0, 500, 28, 208, 400, true), 400);
});

test('colScrollTop: после клика — минимальный сдвиг, видимый пункт не двигаем', () => {
  // пункт уже в зоне видимости (delta 40 при scrollTop 100) — прокрутка не меняется
  assert.strictEqual(dtp.colScrollTop(100, 40, 28, 208, 400, false), 100);
  // пункт выше видимой области — подтягиваем к верхней границе
  assert.strictEqual(dtp.colScrollTop(100, -20, 28, 208, 400, false), 80);
  // пункт ниже видимой области — подтягиваем к нижней границе
  assert.strictEqual(dtp.colScrollTop(100, 200, 28, 208, 400, false), 120);
});

test('minBound: min инпута применяется, если нет значения пары', () => {
  assert.strictEqual(dtp.fmt(dtp.minBound('2026-12-02T15:00', '')),
    '2026-12-02T15:00');
  assert.strictEqual(dtp.fmt(dtp.minBound('2026-12-02T15:00',
    '2026-12-02T14:30')), '2026-12-02T14:30');
  assert.strictEqual(dtp.minBound('', ''), null);
  assert.strictEqual(dtp.minBound('мусор', ''), null);
});
