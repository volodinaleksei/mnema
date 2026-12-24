// Чистые помощники оконного рекорда (recorder.js). Запуск тестов:
// node --test web-bot/test/
//
// Ключ сегмент-файла: url+фрейм + docId документа + окно W. Без docId
// перезагруженный фрейм Zoom давил в тот же fd второй webm-поток —
// склейка двух EBML-потоков, декодер терял чтение на шве (job 16:
// 15 min аудио из 2 ч 18 min совещания).
export function segKey(url, name, docId, w) {
  // url()/name() фрейма не стабильны (SPA-навигация/переименование iframe),
  // docId живёт весь документ. Поле [1] обязано остаться docId:
  // salvage.js делит ключ по "|" и сверяет с browserTotal.
  const framePart = docId ? "doc" : `${url}#${name}`;
  return `${framePart}|${docId || "nodoc"}|w${w}`;
}

// Sanity-итог finalize: настоящая запись не может быть короче wall-clock
// безвстречного окна более чем на slackS. Возвр. дефицит (с) или null.
// Слишком короткие встречи (< minMeetingS) не чекаем: шклы/announce.
export function shortMixWarningS(durationS, wallClockS, minMeetingS = 120, slackS = 60) {
  if (durationS === null || durationS === undefined) return null;
  if (!Number.isFinite(wallClockS) || wallClockS < minMeetingS) return null;
  return durationS < wallClockS - slackS ? wallClockS - durationS : null;
}

// Магический заголовок EBML (начало КАЖДОГО webm/matroska-потока).
export const EBML_MAGIC = Buffer.from([0x1a, 0x45, 0xdf, 0xa3]);

// Сегмент меньше 1 KiB (обрыв MediaRecorder на первом же кадре) amix отвергает
// всей цепочкой: ffmpeg не может открыть такой инжектор (exit 183) — пропадает
// вся запись (job 17: стабиль 955 байт убил микс 53-минутной встречи).
export const MIN_SEGMENT_BYTES = 1024;

export function filterUsableSegs(segs) {
  return (segs || []).filter((s) => (s && s.bytes) >= MIN_SEGMENT_BYTES);
}

// Проверка микса полным декодом: amix с duration=longest должен длиться не короче
// самого длинного декодируемого input (минус шклы на перемотку шва). Если нет —
// микс умер на шве и съел хвост (job 16/17: 72 s из 4000 s), лучше взять
// отдельный фрагмент. mixDecodedS=0/NaN (декод упал) — тоже "хуже".
export function mixWorseThanInput(mixDecodedS, bestInputDecodedS, slackS = 60) {
  if (!Number.isFinite(bestInputDecodedS) || bestInputDecodedS <= 0) return false;
  if (!Number.isFinite(mixDecodedS) || mixDecodedS <= 0) return true;
  return bestInputDecodedS - mixDecodedS > slackS;
}

// Выбор лучшего варианта по ПОЛНОМУ ДЕКОДУ: cands [{p, decodedS, fixed?}].
// пропуск decodedS <= 0 (не читается). fixed (пересобранный чистый
// контейнер) получает бонус slackS — он теряет несколько frames на шве
// перекодирования, но probe/player работают; сырьё (без бонуса) побеждает
// только если ФИКСОВЫЙ вариант съел бы более slackS аудио (mkvmerge,
// "схвативший" 97% payload: 3980 s -> 72 s, — отвергнут).
export function pickBestDecoded(cands, slackS = 60) {
  let best = null;
  for (const c of (cands || [])) {
    if (!c || !Number.isFinite(c.decodedS) || c.decodedS <= 0) continue;
    const score = c.decodedS + (c.fixed ? slackS : 0);
    if (best === null || score > best.score) best = { ...c, score };
  }
  return best;
}

// Диагностика «читаемой пустоты» (job 24): после crash-а web-bot один
// молчальный сегмент (полностью декодируется, Opus CNG ~3.7 kbps) победил
// нечитаемые фрагменты с 38 MB реального аудио — output тишина, сырьё
// удалено. Проверяем итог: слишком низкий bitrate итога (≈CNG-тишина при
// нормальном 64k ≈ 8000 B/s) ИЛИ малое покрытие байтов сырых вкладов.
// Возврат: причина (строка) если итог подозрительный, иначе null.
export function silentOutputReason(sizeBytes, decodedS, totalInputsBytes,
  { rateMinBps = 600, covMin = 0.2, minLongS = 120, minTotalBytes = 1_000_000 } = {}) {
  if (!Number.isFinite(sizeBytes) || sizeBytes <= 0) return "итоговый файл пуст";
  if (Number.isFinite(decodedS) && decodedS >= minLongS) {
    const bps = sizeBytes / decodedS;
    if (bps < rateMinBps)
      return `битрейт итога ~${(bps * 8 / 1000).toFixed(1)} kbps — тишина (CNG), не запись`;
  }
  if (Number.isFinite(totalInputsBytes) && totalInputsBytes >= minTotalBytes
    && sizeBytes < totalInputsBytes * covMin)
    return `итог ${sizeBytes} б из ${totalInputsBytes} б сырых сегментов`;
  return null;
}

// Выбор фрагмента-донора при умершем миксе (job 24): раньше брался просто
// максимальный по полному деку — и молчальный CNG-сегмент (~4 B/s) побеждал
// 38 MB реального аудио, декодер которого умер на шве. Среди фрагментов с
// примерно равным деком (в пределах slackS) предпочитается тот, в котором
// больше байт: тишина CNG занимает в десятки раз меньше места.
// items: [{ s, decodedS }] (decodedS<=0 не читается). Возврат item или null.
export function pickFallbackSeg(items, slackS = 60) {
  const ok = (items || []).filter((it) => it && Number.isFinite(it.decodedS) && it.decodedS > 0);
  if (!ok.length) return null;
  let longest = null;
  for (const it of ok) if (!longest || it.decodedS > longest.decodedS) longest = it;
  let win = longest;
  for (const it of ok) {
    if (it === longest) continue;
    if (longest.decodedS - it.decodedS <= slackS && (it.bytes || 0) > (win.bytes || 0) * 1.2)
      win = it;
  }
  return win;
}

// Отбрасываем старые сырые сегменты при salvage: подозрительные записи (suspect)
// СОХРАНЯЮТ raw.* надолго; после retry в том же каталоге разброс mtime
// {старый run + новый} раздувается и wall-clock оценка, и epoch-по-байтам
// лгут (хвост стартует с позиции старого файла). Текущий процесс —
// последний сгусток mtime, где разрыв между соседними файлами не более gapS.
// segs [{mtimeMs, ...}]; возврат подмножество в порядке mtime.
export function currentRunSegs(segs, gapS = 30 * 60) {
  const withM = (segs || []).filter((s) => s && Number.isFinite(s.mtimeMs));
  if (withM.length < 2) return withM;
  const byM = [...withM].sort((a, b) => a.mtimeMs - b.mtimeMs);
  let start = byM.length - 1;
  while (start > 0 && (byM[start].mtimeMs - byM[start - 1].mtimeMs) / 1000 <= gapS)
    start--;
  return byM.slice(start);
}

// Знаменатель покрытия байтов для silentOutputReason: параллельные окна W
// (кадр x окно, amix на одной шкале времени) пишут одно и то же время —
// сумма по всем раздувает ожидание в N раз и ложит подозрение на легитимной
// записи. Суммируем фрагменты по окну (имя raw.<n>_w<W>.webm), берём максимум:
// длиннейшая параллельная ветка и есть ожидаемый объём итога.
export function coverageBaseBytes(segs) {
  const sums = new Map();
  let any = false;
  for (const s of segs || []) {
    const b = Number((s && s.bytes) || 0);
    any = true;
    const m = /raw\.\d+_w(\d+)/.exec((s && s.p) || "");
    const k = m ? m[1] : "?";
    sums.set(k, (sums.get(k) || 0) + b);
  }
  if (!any) return 0;
  return Math.max(...sums.values());
}

// Эпохи salvage-сегментов по дискам (аудит): параллельные окна (фрейм x окно)
// пишут ОДНО время — аккумулировать байты в порядке n нельзя, иначе каждая
// ветка микса уезжает на длину всех предыдущих. Параллельные сегменты
// заканчиваются почти одновременно (mtime-разрыв мал относительно их
// длительности), поэтом кластеризуем по близости mtime: |Δmtime| меньше
// max(1 с, 25% меньшей оценки длительности bytes/8). Для последовательных
// сегментов mtime-разрыв ≈ их реальной длительности — при оценке ~64 kbps
// это ≥ span, и они остаются разными кластерами даже при завышенной
// оценке байт/сек. Кластеры упорядочены по mtime; внутри кластер делит
// стартовую эпоху, следующий кластер сдвигается на длительность
// предыдущего (max байт кластера / 8 — параллельные ветки пишут одно время,
// тот же принцип, что у max по окнам в coverageBaseBytes).
// segs: [{bytes, mtimeMs, n, ...}] — мутирует epochMs, возврат: тот же список
// в порядке (кластер по mtime, внутри — по n).
export function assignSalvageEpochs(segs, bytesPerMs = 8) {
  const list = (segs || []).filter(Boolean);
  if (!list.length) return [];
  const spanMs = (s) => Math.max(0, Math.round((Number(s.bytes) || 0) / bytesPerMs));
  const mt = (s) => (Number.isFinite(s.mtimeMs) ? s.mtimeMs : 0);
  const ordered = [...list].sort((a, b) => mt(a) - mt(b) || (a.n || 0) - (b.n || 0));
  const clusters = [];
  let cur = null;
  for (const s of ordered) {
    const span = spanMs(s);
    const tol = Math.max(1000, 0.25 * Math.min(span, cur ? cur.minSpan : span));
    if (cur && mt(s) - cur.lastMtime <= tol) {
      cur.members.push(s);
      cur.lastMtime = Math.max(cur.lastMtime, mt(s));
      cur.minSpan = Math.min(cur.minSpan, span);
    } else {
      cur = { lastMtime: mt(s), minSpan: span, members: [s] };
      clusters.push(cur);
    }
  }
  let epoch = 0;
  const out = [];
  for (const c of clusters) {
    for (const m of c.members) m.epochMs = epoch;
    out.push(...c.members.sort((a, b) => (a.n || 0) - (b.n || 0)));
    epoch += Math.round(Math.max(...c.members.map((m) => Number(m.bytes) || 0)) / bytesPerMs);
  }
  return out;
}

// Оффсеты всех EBML-заголовков в буфер. >1 = в одном файле склеены
// несколько MediaRecorder-потоков (шва без шклы, декодер теряет чтение
// за первым потоком — pattern job 16). Файл такого вида режем по
// оффсетам, каждая часть — самостоятельный инжектор микса.
export function ebmlHeaderOffsets(buf) {
  const offs = [];
  let i = 0;
  for (;;) {
    i = buf.indexOf(EBML_MAGIC, i);
    if (i < 0) break;
    offs.push(i);
    i += EBML_MAGIC.length;
  }
  return offs;
}
