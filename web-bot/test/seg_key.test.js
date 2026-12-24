// Тесты чистых помощников оконного рекорда (seg_key.js).
// Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { segKey, shortMixWarningS, ebmlHeaderOffsets, EBML_MAGIC, filterUsableSegs, mixWorseThanInput, pickBestDecoded, silentOutputReason, pickFallbackSeg, coverageBaseBytes, currentRunSegs, assignSalvageEpochs } from "../src/seg_key.js";

const U = "https://corp.vip/w/my/join";

test("одинаковые url/name/окно без смены документа — один ключ", () => {
  assert.equal(segKey(U, "zoom", "doc-1", 1), segKey(U, "zoom", "doc-1", 1));
});

test("смена docId (reload фрейма) — другой ключ, новый segment-файл", () => {
  assert.notEqual(segKey(U, "zoom", "doc-1", 1), segKey(U, "zoom", "doc-2", 1));
});

test("разные окна — разные ключи", () => {
  assert.notEqual(segKey(U, "zoom", "doc-1", 1), segKey(U, "zoom", "doc-1", 2));
});

test("отсутствие docId — стабильный nodoc, не даёт коллизий с реальным id", () => {
  assert.equal(segKey(U, "zoom", undefined, 1), segKey(U, "zoom", null, 1));
  assert.notEqual(segKey(U, "zoom", undefined, 1), segKey(U, "zoom", "doc-1", 1));
});

test("микс нормальной длины — без предупреждения", () => {
  assert.equal(shortMixWarningS(2 * 3600, 2 * 3600 + 5), null);
});

test("микс короче wall-clock более slack — warning с дефицитом", () => {
  const w = shortMixWarningS(936, 2 * 3600 + 8 * 60);
  assert.ok(w !== null && w > 6000);
});

test("в пределах slack (60 с) — без warning", () => {
  assert.equal(shortMixWarningS(3600, 3600 + 30), null);
});

test("короткая встреча (<2 min) — не чекаем", () => {
  assert.equal(shortMixWarningS(10, 60), null);
});

test("durationS null (ffprobe не ответил) — без warning", () => {
  assert.equal(shortMixWarningS(null, 7200), null);
});

test("wall-clock NaN / null — без warning", () => {
  assert.equal(shortMixWarningS(600, NaN), null);
  assert.equal(shortMixWarningS(600, null), null);
});

test("один поток — один offset в начале", () => {
  const buf = Buffer.concat([EBML_MAGIC, Buffer.alloc(100, 7)]);
  assert.deepEqual(ebmlHeaderOffsets(buf), [0]);
});

test("два склеенных потока — два offset-а (pattern job 16)", () => {
  const buf = Buffer.concat([EBML_MAGIC, Buffer.alloc(50), EBML_MAGIC, Buffer.alloc(50)]);
  assert.deepEqual(ebmlHeaderOffsets(buf), [0, 54]);
});

test("пустой буфер — пустой список", () => {
  assert.deepEqual(ebmlHeaderOffsets(Buffer.alloc(0)), []);
});

test("нет magic — пустой список", () => {
  assert.deepEqual(ebmlHeaderOffsets(Buffer.from("xxxxxxxxxxxx")), []);
});

// --- filterUsableSegs (регрессия job 17: стабиль 955 B убил amix целиком) ---

test("сегмент меньше 1 KiB отбрасывается", () => {
  const out = filterUsableSegs([{ p: "a", bytes: 955 }, { p: "b", bytes: 5000 }]);
  assert.deepEqual(out.map((s) => s.p), ["b"]);
});

test("сегмент ровно 1 KiB — остаётся (граница)", () => {
  const out = filterUsableSegs([{ p: "a", bytes: 1024 }]);
  assert.equal(out.length, 1);
});

test("null/undefined в списке — не падает, отбрасывается", () => {
  assert.deepEqual(filterUsableSegs([null, undefined, { p: "a", bytes: 2048 }]).map((s) => s.p), ["a"]);
  assert.deepEqual(filterUsableSegs(null), []);
  assert.deepEqual(filterUsableSegs(undefined), []);
});

test("bytes=0 / отсутствующий bytes — отбрасывается", () => {
  assert.deepEqual(filterUsableSegs([{ p: "a", bytes: 0 }, { p: "b" }]), []);
});

// --- mixWorseThanInput: микс короче лучшего входа (регрессия job 16/17) ---

test("микс 72 с против входа 3980 с — хуже (порог 60 с превышен)", () => {
  assert.equal(mixWorseThanInput(72, 3980), true);
});

test("микс в пределах slack — не хуже", () => {
  assert.equal(mixWorseThanInput(3950, 3980), false);
  assert.equal(mixWorseThanInput(3981, 3980), false);
});

test("микс 0 (декод упал) при живом входе — хуже", () => {
  assert.equal(mixWorseThanInput(0, 100), true);
  assert.equal(mixWorseThanInput(null, 100), true);
  assert.equal(mixWorseThanInput(NaN, 100), true);
});

test("вход 0/NaN (ничего не читается) — не хуже, fallback бессмыслен", () => {
  assert.equal(mixWorseThanInput(0, 0), false);
  assert.equal(mixWorseThanInput(50, NaN), false);
});

// --- pickBestDecoded: выбор ремонта по полному декоду ---

test("ffmpeg-fix читается дальше, чем сырое+mkvmerge — побеждает fix", () => {
  const w = pickBestDecoded([
    { p: "raw", decodedS: 3980 },
    { p: "mkv", decodedS: 72, fixed: true },
    { p: "ffx", decodedS: 3980, fixed: true },
  ]);
  assert.equal(w.p, "ffx");
});

test("mkvmerge съел payload (72 с) — берём сырое, а не 「починенный」", () => {
  const w = pickBestDecoded([
    { p: "raw", decodedS: 3980 },
    { p: "mkv", decodedS: 72, fixed: true },
  ]);
  assert.equal(w.p, "raw");
});

test("ничего не читается (все decodedS=0) — null", () => {
  assert.equal(pickBestDecoded([{ p: "a", decodedS: 0 }, { p: "b", decodedS: 0, fixed: true }]), null);
  assert.equal(pickBestDecoded([]), null);
  assert.equal(pickBestDecoded(null), null);
});

test("пустой mkvmerge (decodedS=0) отклоняется, сырое берётся", () => {
  const w = pickBestDecoded([{ p: "raw", decodedS: 100 }, { p: "mkv", decodedS: 0, fixed: true }]);
  assert.equal(w.p, "raw");
});

test("fixed получает bonus slack: сырое 100 vs fixed 99 — берётся fixed", () => {
  const w = pickBestDecoded([{ p: "raw", decodedS: 100 }, { p: "ffx", decodedS: 99, fixed: true }]);
  assert.equal(w.p, "ffx");
});

test("fixed проигрывает с дефицитом более slack — берётся сырое", () => {
  const w = pickBestDecoded([{ p: "raw", decodedS: 200 }, { p: "ffx", decodedS: 139.9, fixed: true }]);
  assert.equal(w.p, "raw");
});

// --- silentOutputReason: «читаемая тишина» итога (регрессия job 24) ---

test("итог длинный: файл 3.7 kbps CNG, long duration — тишина", () => {
  // 1.6 MB итог при 58 мин ≈ 4.6 B/s — CNG-тишина при штатном 8000 B/s
  assert.match(silentOutputReason(1_607_114, 3522, 39_979_779), /тишина/);
});

test("нормальный итог 64 kbps (8000 B/s) с покрытием — не тишина", () => {
  assert.equal(silentOutputReason(8000 * 3500, 3500, 8000 * 3500), null);
});

test("итог мал по байтам относительно сырых вкладов — подозрение", () => {
  assert.match(silentOutputReason(100_000, 3500, 20_000_000), /сырых|тишина/);
});

test("итог мал по байтам при нормальном bitrate — подозрение по покрытию", () => {
  // 200 сек нормального аудио (8000 B/s) но сырых вкладов 20 MB: итог 1.6 MB
  // < 20% от 20 MB, bitrate в норме — ловится именно покрытием
  assert.match(silentOutputReason(1_600_000, 200, 20_000_000), /сырых/);
});

test("короткий итог (< minLongS) проверку по bitrate не ловится", () => {
  assert.equal(silentOutputReason(3000, 30, 3000), null);
});

test("малая сумма сырых (<1 MB) — покрытие не проверяется", () => {
  assert.equal(silentOutputReason(100_000, 15, 500_000), null);
});

test("пустой/nil итог — подозрение", () => {
  assert.match(silentOutputReason(0, 100, 5_000_000), /пуст/);
  assert.match(silentOutputReason(null, 100, 5_000_000), /пуст/);
});

// --- pickFallbackSeg: донор при умершем миксе (регрессия job 24) ---

test("молчаливый CNG 3522 с против 3480 с реального аудио — берём по байтам", () => {
  const win = pickFallbackSeg([
    { s: "silence", decodedS: 3522, bytes: 1_607_114 },   // CNG ~4 B/s
    { s: "real", decodedS: 3480, bytes: 28_000_000 },     // ~8000 B/s
  ]);
  assert.equal(win.s, "real");
});

test("разница декода > slack — берётся длиннейший, байты не решают", () => {
  const win = pickFallbackSeg([
    { s: "long", decodedS: 3522, bytes: 100_000 },
    { s: "short-fat", decodedS: 100, bytes: 30_000_000 },
  ]);
  assert.equal(win.s, "long");
});

test("один фрагмент — он и есть донор", () => {
  const win = pickFallbackSeg([{ s: "only", decodedS: 10, bytes: 5000 }]);
  assert.equal(win.s, "only");
});

test("ничего не читается / пустой вход — null", () => {
  assert.equal(pickFallbackSeg([{ s: "a", decodedS: 0, bytes: 10 }, { s: "b", bytes: 999 }]), null);
  assert.equal(pickFallbackSeg([]), null);
  assert.equal(pickFallbackSeg(null), null);
});

// --- coverageBaseBytes: знаменатель покрытия по параллельным окнам (audit 28ac08e) ---

test("одно окно — знаменатель равен сумме фрагментов", () => {
  assert.equal(coverageBaseBytes([
    { p: "/j/raw.0_w1.webm", bytes: 100 },
    { p: "/j/raw.1_w1.webm", bytes: 250 },
  ]), 350);
});

test("два параллельных окна — max по окну, не сумма всех", () => {
  assert.equal(coverageBaseBytes([
    { p: "/j/raw.0_w1.webm", bytes: 1000 },
    { p: "/j/raw.1_w1.webm", bytes: 1000 },
    { p: "/j/raw.2_w2.webm", bytes: 3000 },   // ветка w2 дешевле
  ]), 3000);
});

test("части нарезки (partOf `<.p<k>`) — в точке окна и суммируются с ним", () => {
  assert.equal(coverageBaseBytes([
    { p: "/j/raw.0_w1.webm.p0.webm", bytes: 400 },
    { p: "/j/raw.0_w1.webm.p1.webm", bytes: 600 },
  ]), 1000);
});

test("имя без окна (не raw_*) — отдельный key, не теряется", () => {
  assert.equal(coverageBaseBytes([{ p: "whatever.bin", bytes: 42 }]), 42);
});

test("пустой/null вход — 0", () => {
  assert.equal(coverageBaseBytes([]), 0);
  assert.equal(coverageBaseBytes(null), 0);
});

// --- currentRunSegs: отрезание старых leftover-ов (audit 28ac08e) ---

const MIN = 60_000;

test("сплошной mtime без разрыва — все сегменты текущего проц-а", () => {
  const segs = [0, 1, 2].map((i) => ({ p: `raw.${i}_w1.webm`, mtimeMs: 1000 + i * MIN }));
  assert.deepEqual(currentRunSegs(segs).map((s, _i) => s.p), segs.map((s) => s.p));
});

test("старый leftover (разрыв > gap) — отрезается, берётся последний сплошной", () => {
  const old = { p: "raw.0_w1.webm", mtimeMs: 0 };                 // два дня назад
  const now = [1, 2, 3].map((i) => ({ p: `raw.${i}_w1.webm`, mtimeMs: 86400_000 + i * MIN }));
  const run = currentRunSegs([old, ...now.map((s) => ({ ...s }))]);
  assert.deepEqual(run.map((s) => s.p), now.map((s) => s.p));
});

test("два разрыва — только последний (крайний) проц", () => {
  const s1 = { p: "a", mtimeMs: 0 };
  const s2 = { p: "b", mtimeMs: 86400_000 };
  const s3 = { p: "c", mtimeMs: 86400_000 + MIN };
  assert.deepEqual(currentRunSegs([s1, s2, s3]).map((s) => s.p), ["b", "c"]);
});

test("один сегмент / нет mtime — без отрезки; пустой — []", () => {
  assert.deepEqual(currentRunSegs([{ p: "x", mtimeMs: 5 }]), [{ p: "x", mtimeMs: 5 }]);
  assert.deepEqual(currentRunSegs([{ p: "x", mtimeMs: 5 }, { p: "y" }]), [{ p: "x", mtimeMs: 5 }]);
  assert.deepEqual(currentRunSegs([]), []);
  assert.deepEqual(currentRunSegs(null), []);
});

// --- assignSalvageEpochs: кластеризация параллельных окон salvage ---

test("assignSalvageEpochs: один сегмент — эпоха 0", () => {
  const segs = assignSalvageEpochs([{ p: "a", bytes: 8000, mtimeMs: 5000, n: 0 }]);
  assert.equal(segs.length, 1);
  assert.equal(segs[0].epochMs, 0);
});

test("assignSalvageEpochs: последовательные сегменты — сдвиг на длительность предыдущего", () => {
  // интервалы записи [0, 1с] и [2с, 3с] не перекрываются
  const segs = assignSalvageEpochs([
    { p: "a", bytes: 8000, mtimeMs: 1000, n: 0 },
    { p: "b", bytes: 8000, mtimeMs: 3000, n: 1 },
  ]);
  assert.equal(segs[0].epochMs, 0);
  assert.equal(segs[1].epochMs, 1000);
});

test("assignSalvageEpochs: параллельные окна с перекрывающимся mtime делят эпоху", () => {
  const segs = assignSalvageEpochs([
    { p: "a", bytes: 8000, mtimeMs: 5000, n: 0 },
    { p: "b", bytes: 16000, mtimeMs: 5000, n: 1 },
  ]);
  assert.equal(segs[0].epochMs, 0);
  assert.equal(segs[1].epochMs, 0, "параллельная ветка не уезжает на байты первой");
});

test("assignSalvageEpochs: последовательные с завышенной оценкой байт/сек не склеиваются", () => {
  // реальный битрейт выше 64 kbps: bytes/8 даёт span 4с при реальных 2с
  const segs = assignSalvageEpochs([
    { p: "a", bytes: 32000, mtimeMs: 2000, n: 0 },
    { p: "b", bytes: 32000, mtimeMs: 4000, n: 1 },
  ]);
  assert.equal(segs[0].epochMs, 0);
  assert.equal(segs[1].epochMs, 4000, "последовательный сегмент не слит с предыдущим");
});

test("assignSalvageEpochs: параллельные окна с небольшим разрывом mtime — один кластер", () => {
  const segs = assignSalvageEpochs([
    { p: "a", bytes: 8000, mtimeMs: 5000, n: 0 },
    { p: "b", bytes: 16000, mtimeMs: 5700, n: 1 },
  ]);
  assert.equal(segs[0].epochMs, 0);
  assert.equal(segs[1].epochMs, 0);
});

test("assignSalvageEpochs: длительность кластера — max байт, а не сумма веток", () => {
  // две параллельные ветки (a, b) + следующий последовательный сегмент (c)
  const segs = assignSalvageEpochs([
    { p: "a", bytes: 8000, mtimeMs: 1000, n: 0 },
    { p: "b", bytes: 24000, mtimeMs: 1000, n: 1 },
    { p: "c", bytes: 8000, mtimeMs: 20_000, n: 2 },
  ]);
  assert.equal(segs[0].epochMs, 0);
  assert.equal(segs[1].epochMs, 0);
  assert.equal(segs[2].epochMs, 3000, "сдвиг на max(8000, 24000)/8, а не на сумму");
});

test("assignSalvageEpochs: порядок возврата — кластеры по mtime, внутри по n", () => {
  const segs = assignSalvageEpochs([
    { p: "c", bytes: 8000, mtimeMs: 20_000, n: 2 },
    { p: "b", bytes: 8000, mtimeMs: 1000, n: 1 },
    { p: "a", bytes: 8000, mtimeMs: 1000, n: 0 },
  ]);
  assert.deepEqual(segs.map((s) => s.p), ["a", "b", "c"]);
});

test("assignSalvageEpochs: пустой/null вход — []", () => {
  assert.deepEqual(assignSalvageEpochs([]), []);
  assert.deepEqual(assignSalvageEpochs(null), []);
});

test("SPA-смена url/name при том же docId не создаёт новый сегмент", () => {
  assert.equal(segKey("https://a/join", "zoom", "doc-1", 1),
               segKey("https://a/meeting", "renamed", "doc-1", 1));
});

test("поле docId остаётся вторым для salvage", () => {
  assert.equal(segKey("https://a", "zoom", "doc-1", 2).split("|")[1], "doc-1");
});

test("без docId разные url/name по-прежнему различаются", () => {
  assert.notEqual(segKey("https://a", "zoom", null, 1),
                  segKey("https://b", "zoom", null, 1));
});
