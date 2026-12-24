// Finalize записи и восстановление по сырым сегментам. Выехало из recorder.js,
// чтобы тесты (node --test) и salvage путь не тянули playwright.
//
// Finalize: сырые сегменты (raw.<n>_w<W>.webm, по одному на фрейм-пайплайн/окно)
// склеиваются adelay+amix в один webm с валидацией ПО ПОЛНОМУ ДЕКОДУ; при
// подозрении на потерю сырые файлы СОХРАНЯЮТСЯ для ручного восстановления.
//
// salvageFromDisk: упавший web-bot (restart/убийство) оставляет на диске
// raw.*_w*.webm без финального webm — собираем их по именам с оценкой эпох
// по mtime/байтам (параллельные окна кластеризуются, см. assignSalvageEpochs)
// и пушим в тот же finalize.
import fs from "node:fs";
import path from "node:path";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { shortMixWarningS, filterUsableSegs, mixWorseThanInput, pickBestDecoded, MIN_SEGMENT_BYTES, silentOutputReason, pickFallbackSeg, coverageBaseBytes, currentRunSegs, assignSalvageEpochs, EBML_MAGIC } from "./seg_key.js";
import { decodedAudioSeconds, reencodeWebm } from "./webm_fix.js";
import { parseRawSegName } from "./record_guard.js";

const execFileP = promisify(execFile);
const EXEC_TIMEOUT_MS = 2 * 60 * 60 * 1000;
const ERROR = "error";

function execFileT(cmd, args, opts = {}) {
  return execFileP(cmd, args, {
    timeout: EXEC_TIMEOUT_MS,
    maxBuffer: 16 * 1024 * 1024,
    ...opts,
  });
}

// #6: атомарная копия — пишем в tmp и перемещаем. Раньше прямой
// copyFileSync на crash-е оставлял обрезанный webmPath, который salvage
// потом признавал «уже finalize» (проверка size>0) и пропускал пересборку,
// когда сырьё уже удалено. #13: поиски EBML-magic без загрузки всего файла
// в RAM (6-ч запись ~170 MB/сегмент -> OOM в контейнерном лимите).
function copyAtomic(src, dst) {
  const tmp = `${dst}.tmp.${process.pid}`;
  fs.copyFileSync(src, tmp);
  fs.renameSync(tmp, dst);
}

function ebmlOffsetsStream(p) {
  // Поиски всех EBML-magic в файле без загрузки всего файла в RAM. Классический
  // overlap-поиск: carry = последние (MAGIC_LEN-1) байтов предыдущего чанка;
  // каждая находка включает >= 1 новых байтов, поэтому не дублируется.
  const SCAN = 8 * 1024 * 1024;
  const carryMax = EBML_MAGIC.length - 1;
  const offs = [];
  const fd = fs.openSync(p, "r");
  try {
    let pos = 0;
    let carry = Buffer.alloc(0);
    for (;;) {
      const chunk = Buffer.allocUnsafe(SCAN);
      const r = fs.readSync(fd, chunk, 0, SCAN, pos);
      if (r <= 0) break;
      const buf = carry.length ? Buffer.concat([carry, chunk.subarray(0, r)])
                               : chunk.subarray(0, r);
      const base = pos - carry.length; // абсолютный путь для buf[0]
      let i = 0;
      for (;;) {
        i = buf.indexOf(EBML_MAGIC, i);
        if (i < 0) break;
        offs.push(base + i);
        i += EBML_MAGIC.length;
      }
      carry = Buffer.from(chunk.subarray(Math.max(0, r - carryMax), r));
      pos += r;
      if (r < SCAN) break;
    }
  } finally {
    fs.closeSync(fd);
  }
  return offs;
}

// ------------------------------------------------------------- finalize
// segs: [{p, bytes, epochMs}] — по одному webm-потоку на фрейм-пайплайн;
// общий хронометраж — epochMs (Date.now момента rec.start() по часам
// контейнера). База шклы — первый сегмент. Один сегмент без шва — просто
// копируем. Возврат: {webm, wav|null, mp3|null, duration_s, sizes}; ok определяет
// вызывающий по наличию/readable webm. ASYNC: все внешние процессы
// (ffmpeg/ffprobe/mkvmerge) не должны блокировать event-loop web-bot.
export async function finalize(jobId, segs, webmPath, wavPath, mp3Path, state, end, onEvent) {
  let durationS = null;
  const tooSmall = (segs || []).filter((s) => s.bytes > 0 && s.bytes < MIN_SEGMENT_BYTES);
  const real = filterUsableSegs((segs || []).filter((s) => s.bytes > 0 && fs.existsSync(s.p)
    && fs.statSync(s.p).size > 0))
    .sort((a, b) => (a.epochMs || 0) - (b.epochMs || 0));
  if (tooSmall.length)
    onEvent(ERROR, `отброшено сегментов <1 KiB: ${tooSmall.length} — amix падает на нечитаемом входе целиком (job 17)`);
  // 1) Страховка одного из нюансов: если в сегмент записан >1 EBML-заголовка, внутри
  // него склеены несколько MediaRecorder-потоков (шва) — декодер теряет чтение
  // за первым. Режем по оффсетам; части идут в микс отдельно (эпоха следующей
  // части оценивается по байтам: ~8 KB/s при 64 kbps).
  const inputs = [];
  for (const s of real) {
    let parts = [s];
    try {
      const offs = ebmlOffsetsStream(s.p);
      if (offs.length > 1) {
        onEvent(ERROR, `сегмент ${path.basename(s.p)}: склеено ${offs.length} потоков — режу по швам`);
        parts = [];
        for (let k = 0; k < offs.length; k++) {
          const from = offs[k];
          const to = k + 1 < offs.length ? offs[k + 1] : fs.statSync(s.p).size;
          if (to - from < 1024) continue; // случайное совпадение magic в opus-данных
          const pp = `${s.p}.p${k}.webm`;
          const wfd = fs.openSync(pp, "w");
          const chunk = Buffer.allocUnsafe(to - from);
          const rfd = fs.openSync(s.p, "r");
          fs.readSync(rfd, chunk, 0, to - from, from);
          fs.writeSync(wfd, chunk);
          fs.closeSync(rfd); fs.closeSync(wfd);
          const epochMs = (s.epochMs || 0)
            + Math.round((k === 0 ? 0 : offs[k] - offs[0]) / 8); // байт -> ms при 64kbps
          parts.push({ p: pp, bytes: to - from, epochMs, partOf: s.p });
        }
      }
    } catch { /* не прочитались — как есть одним фрагментом */ }
    inputs.push(...parts);
  }
  // ?? а не ||: у первого salvage-сегмента epochMs может быть легитимным 0 —
  // || уводил базу в Date.now(), и все adelay в миксе схлопывались в 0
  // (параллельные ветки накладывались друг на друга в t=0).
  const base = (inputs[0] && inputs[0].epochMs) ?? Date.now();
  const tmpMix = webmPath + ".mix.webm";
  try { fs.rmSync(tmpMix, { force: true }); } catch { /* */ }
  // tmp реэнкода донора, оставленный crash-ем прошлого процесса: не «уже
  // finalize», но и не мусор — подчищаем перед своей сборкой
  try {
    const dir = path.dirname(webmPath);
    const prefix = path.basename(webmPath) + ".donor.";
    for (const f of fs.readdirSync(dir)) {
      if (f.startsWith(prefix)) fs.rmSync(path.join(dir, f), { force: true });
    }
  } catch { /* */ }
  try {
    if (inputs.length === 1) {
      fs.copyFileSync(inputs[0].p, tmpMix);
    } else {
      try {
        await mixSegments(inputs, base, tmpMix);
      } catch (e2) {
        onEvent(ERROR, `микс упал (${String(e2.message).slice(0, 120)}) — проверяю фрагменты`);
        // Один непрочитанный фрагмент убивает всю цепочку amix (job 17).
        // Лечим каждый непрочитанный реэнкодом ignore_err, нелечимые
        // исключаем и повторяем микс один раз.
        const fixed = [];
        for (const s of inputs) {
          if (await decodedAudioSeconds(s.p) > 0) { fixed.push(s); continue; }
          const fx = `${s.p}.fix.webm`;
          if (await reencodeWebm(s.p, fx)) fixed.push({ ...s, p: fx, sanitized: true });
          else onEvent(ERROR, `фрагмент ${path.basename(s.p)} не читается и не лечится — исключаю из микса`);
        }
        try {
          if (fixed.length === 1 && fixed[0].p !== inputs[0].p) {
            onEvent(ERROR, "повторный микс: прочитан только один фрагмент");
            fs.copyFileSync(fixed[0].p, tmpMix);
          } else if (fixed.length > 1) {
            onEvent(ERROR, `повторный микс из ${fixed.length} прочитанных фрагментов`);
            await mixSegments(fixed, base, tmpMix);
          } else if (fixed.length === 1) {
            fs.copyFileSync(fixed[0].p, tmpMix);
          }
        } catch (e3) {
          onEvent(ERROR, `повторный микс тоже упал (${String(e3.message).slice(0, 120)})`);
        } finally {
          for (const f of fixed) {
            if (f.sanitized) { try { fs.rmSync(f.p, { force: true }); } catch { /* */ } }
          }
        }
      }
    }
    // Валидация результата ПОЛНЫМ ДЕКОДОМ: amix может упасть на повреждённом
    // входе уже на шве, оставив непустой обрыв, а probe такого и вовсе не
    // показывает — дальний «ремонт» mkvmerge съедал данные (job 17: 3980 s ->
    // 72 s). Если микс короче лучшего декодируемого фрагмента, создаём
    // вывод пересборкой того фрагмента реэнкодом (читает через повреждения).
    let useFallback = false, bestSeg = null;
    const mixDec = fs.existsSync(tmpMix) ? await decodedAudioSeconds(tmpMix) : 0;
    if (inputs.length > 1) {
      // job 24: молчальный CNG-сегмент (3.7 kbps) декодируется целиком и
      // по одним секундам побеждал 38 MB реального аудио в подозрительных
      // фрагментах. Среди примерно равных по деку предпочитаем по байтам.
      const items = [];
      let bestDec = 0;
      for (const s of inputs) {
        const d = await decodedAudioSeconds(s.p);
        items.push({ s, decodedS: d, bytes: s.bytes });
        if (d > bestDec) bestDec = d;
      }
      bestSeg = (pickFallbackSeg(items) || {}).s || null;
      useFallback = bestSeg !== null && mixWorseThanInput(mixDec, bestDec);
      if (useFallback)
        onEvent(ERROR, `микс прочитался на ${Math.round(mixDec)} c из ${Math.round(bestDec)} c `
          + `— восстанавливаю реэнкодом фрагмента ${path.basename(bestSeg.p)}`);
    }
    if (useFallback) {
      // микс отвергнут полным декодом (хуже лучшего фрагмента): итог —
      // пересбор донора. Если reencode не удался, отвергнутый микс всё равно
      // НЕ продвигаем (это именно тот сценарий, от которого защищались
      // job 17/24) — берём атомарную копию наиболее крупного сырья.
      // Реэнкод — в tmp + rename: прямая запись в webmPath при crash-е
      // оставляла обрезанный файл, который salvageFromDisk признавал
      // «уже finalize» (size>0) и отдавал в API без пересборки.
      const donorTmp = `${webmPath}.donor.${process.pid}.webm`;
      let donorOk = false;
      try {
        donorOk = await reencodeWebm(bestSeg.p, donorTmp);
        if (donorOk) fs.renameSync(donorTmp, webmPath);
      } finally {
        try { fs.rmSync(donorTmp, { force: true }); } catch { /* */ }
      }
      if (!donorOk) {
        onEvent(ERROR, "reencode донора не удался — беру копию крупнейшего сырого фрагмента");
        const biggest = [...inputs].sort((a, b) => b.bytes - a.bytes)[0];
        if (biggest) { try { copyAtomic(biggest.p, webmPath); } catch { /* */ } }
      }
    } else if (mixDec > 0) {
      fs.renameSync(tmpMix, webmPath);
    } else if (fs.existsSync(tmpMix) && fs.statSync(tmpMix).size > 0) {
      // декод микса не удался (probe=0), но файл не пустой — последний шанс
      fs.renameSync(tmpMix, webmPath);
    } else {
      const biggest = [...inputs].sort((a, b) => b.bytes - a.bytes)[0];
      if (biggest) { try { copyAtomic(biggest.p, webmPath); } catch { /* */ } }
    }
  } catch (e) {
    /* больше всего потоков — берём наиболее полный без шклы */
    if (!fs.existsSync(webmPath) || fs.statSync(webmPath).size === 0) {
      const biggest = [...inputs].sort((a, b) => b.bytes - a.bytes)[0];
      if (biggest) { try { copyAtomic(biggest.p, webmPath); } catch { /* */ } }
    }
  } finally {
    try { fs.rmSync(tmpMix, { force: true }); } catch { /* */ }
  }

  // починка повреждённого webm, если контейнер не читается. Берём
  // вариант с наилучшим ПОЛНЫМ ДЕКОДОМ. Сравниваем варианты ПО ПОЛНОМУ ДЕКОДУ
  // (ffmpeg-reencode с ignore_err, mkvmerge, сам исходный) и берём наилучший:
  // mkvmerge на оборванном без cues может съесть 97% payload (job 17).
  if (!await probeDuration(webmPath)) {
    const cands = [{ p: webmPath, decodedS: await decodedAudioSeconds(webmPath) }];
    const ff = webmPath + ".fffix.webm";
    if (await reencodeWebm(webmPath, ff)) cands.push({ p: ff, decodedS: await decodedAudioSeconds(ff), fixed: true });
    try {
      const fixed = webmPath + ".fixed.webm";
      await execFileT("mkvmerge", ["-o", fixed, webmPath]);
      if (fs.existsSync(fixed) && fs.statSync(fixed).size > 0)
        cands.push({ p: fixed, decodedS: await decodedAudioSeconds(fixed), fixed: true });
    } catch (e) { /* mkvmerge не всегда спасает */ }
    const winner = pickBestDecoded(cands);
    for (const c of cands)
      if (winner && c.p !== winner.p && c.p !== webmPath) { try { fs.rmSync(c.p, { force: true }); } catch { /* */ } }
    if (winner && winner.p !== webmPath) { try { fs.renameSync(winner.p, webmPath); } catch { /* */ } }
  }
  try {
    durationS = await probeDuration(webmPath);
  } catch { durationS = null; }
  let suspect = false;
  // sanity: итог — «читаемая тишина»? job 24: после crash-а fallback взял
  // молчальный но читаемый сегмент (3522 s CNG), а 38 MB реального аудио в
  // нечитаемых фрагментах были удалены как «отработанные». Проверка по
  // байтам/битрейту итога относительно сырых вкладов — единственная, которая
  // ловит это если wall-clock и probe в порядке.
  // Знаменатель — ожидаемый объём одной параллельной ветки (max по окнам), не
  // сумма всех: N параллельных окон (фрейм x окно) пишут одно время, а amix
  // даёт один итоговый пакет; сумма из N веток ложит подозрение на легитимной
  // multi-оконной записи (audit 28ac08e).
  const totalInputsBytes = coverageBaseBytes(inputs);
  const outSize = fs.existsSync(webmPath) ? fs.statSync(webmPath).size : 0;
  const outDecodedS = durationS || await decodedAudioSeconds(webmPath);
  const silentReason = silentOutputReason(outSize, outDecodedS || 0, totalInputsBytes);
  if (silentReason) {
    suspect = true;
    onEvent(ERROR, `запись под вопросом: ${silentReason} при ${totalInputsBytes} б сырых сегментов `
      + `— сырые сегменты сохранены, нужна ручная пересборка`);
  }
  // sanity: микс заметно короче wall-clock записи — потерянный хвост (job
  // 16) — сигналим в events оператора И СОХРАНЯЕМ сырые сегменты: без них
  // встреча невосстановима.
  const wallS = state.joinedAt ? (Date.now() - state.joinedAt) / 1000 : state.wallClockEstimateS;
  if (Number.isFinite(wallS)) {
    const warnS = shortMixWarningS(durationS, wallS);
    if (warnS !== null) {
      suspect = true;
      onEvent(ERROR, `длительность записи ${Math.round(durationS)} c заметно короче встречи `
        + `(${Math.round(wallS)} c) — часть аудио потеряна при склейке`);
    }
  }
  // 2) Сверка: browser (накопительный __mnemaTotal по всем документам) vs записанное
  // на диск. Большое несоответствие = пропажа между drain-ами — тоже сохраняем.
  const writtenByDoc = new Map();
  for (const s of segs) {
    if (!s.key) continue;
    const docPart = s.key.split("|")[1] || "";
    writtenByDoc.set(docPart, (writtenByDoc.get(docPart) || 0) + s.bytes);
  }
  let browserBytes = 0, writtenBytes = 0;
  for (const [k, tot] of Object.entries(state.browserTotal || {})) {
    const docPart = k.split("|")[1] || "";
    browserBytes += tot;
    writtenBytes += writtenByDoc.get(docPart) || 0;
  }
  if (browserBytes > 1_000_000 && writtenBytes < browserBytes * 0.9) {
    suspect = true;
    onEvent(ERROR, `записано ${writtenBytes} байт из ${browserBytes}, выброшенных браузером — часть аудио потеряна`);
  }
  // wav и mp3 (mp3 сразу)
  let wavOk = false, mp3Ok = false;
  try {
    await execFileT("ffmpeg", ["-y", "-err_detect", "ignore_err", "-i", webmPath,
      "-ar", "16000", "-ac", "1", wavPath]);
    wavOk = fs.existsSync(wavPath);
  } catch (e) { /* worker повторит */ }
  try {
    await execFileT("ffmpeg", ["-y", "-err_detect", "ignore_err", "-i", webmPath,
      "-ar", "44100", "-ac", "1", "-b:a", "64k", mp3Path]);
    mp3Ok = fs.existsSync(mp3Path);
  } catch (e) { /* mp3 encoder недоступен — разрешено выдать webm */ }
  const sizes = {};
  if (suspect) {
    // не ломаем сырые файлы: при подозрении на потерю это единственная
    // возможность восстановить встречу вручную (raw.*_w*.webm в каталоге job)
    onEvent(ERROR, "сырые сегменты сохранены в каталоге задачи для ручного восстановления");
  } else {
    for (const p of segs) { try { fs.rmSync(p.p, { force: true }); } catch { /* */ } }
  }
  for (const p of inputs) {
    if (!p.partOf) continue; // выдвижки разрезки — всегда короткие: удаляем
    try { fs.rmSync(p.p, { force: true }); } catch { /* */ }
  }
  for (const [k, p] of [["webm", webmPath], ["wav", wavPath], ["mp3", mp3Path]])
    if (fs.existsSync(p)) sizes[k] = fs.statSync(p).size;
  // #5: раньше всегда `ok: true`, и при отсутствующем/обрезанном итоге
  // runTask отправлял finished с путём в несуществующий файл (API
  // пишет audio_files по этому пути). ok = итог реально на месте и непустой.
  const produced = fs.existsSync(webmPath) && fs.statSync(webmPath).size > 0;
  return {
    ok: produced, fail_reason: produced ? undefined : "no_output",
    webm: webmPath, wav: wavOk ? wavPath : null,
    mp3: mp3Ok ? mp3Path : null, duration_s: durationS, sizes,
    end_reason: (end && end.reason) || "salvage",
  };
}

// atrim до armEpoch + adelay после него + amix в один webm (normalize=0 —
// без падения уровня). Все сегменты на одной глобальной шкале времени.
export async function mixSegments(real, base, outPath) {
  // ignore_err: повреждённые кадры в середине потока не должны умертвить
  // весь amix — это input-опция, перед каждым -i (для всех входов).
  const args = ["-y"];
  for (const s of real) args.push("-err_detect", "ignore_err", "-i", s.p);
  const parts = [];
  const labels = [];
  real.forEach((s, i) => {
    const epoch = s.epochMs ?? base;
    const delayMs = Math.max(0, Math.round(epoch - base));
    parts.push(`[${i}:a]aresample=48000,adelay=${delayMs}|${delayMs}[a${i}]`);
    labels.push(`[a${i}]`);
  });
  const chain = labels.length === 1
    ? `${labels[0]}anull[out]`
    : `${labels.join("")}amix=inputs=${real.length}:duration=longest:normalize=0[out]`;
  parts.push(chain);
  await execFileT("ffmpeg", [...args,
    "-filter_complex", parts.join(";"),
    "-map", "[out]", "-c:a", "libopus", "-b:a", "64k", outPath],
  { timeout: 600000, maxBuffer: 16 * 1024 * 1024 });
}

export async function probeDuration(p) {
  try {
    const { stdout: out } = await execFileT("ffprobe", ["-v", "quiet", "-print_format", "json",
      "-show_format", p], { encoding: "utf8" });
    return parseFloat(JSON.parse(out).format.duration) || 0;
  } catch { return 0; }
}

// ------------------------------------------- salvage: записи нет, сырые файлы есть
// По каталогу задачи собираем сырые сегменты `raw.<n>_w<W>.webm` (n —
// порядок создания) в сегменты finalize. Эпоха, которую помнит только
// в памяти web-bot, на диске отсутствует — оцениваем по mtime и наполнению:
// интервал записи ≈ [mtime - bytes/8, mtime] (~8 KB/s при 64 kbps);
// перекрывающиеся интервалы (параллельные окна фрейм x окно пишут одно
// время) кластеризуются в assignSalvageEpochs и делят эпоху кластера.
export function rawSegsFromDisk(jobDir) {
  let names;
  try { names = fs.readdirSync(jobDir); } catch { return []; }
  const segs = [];
  for (const name of names) {
    const m = parseRawSegName(name);
    if (!m) continue; // не сырой сегмент (splits `.p<k>.webm` и прочие не подходят)
    const p = path.join(jobDir, name);
    let st;
    try { st = fs.statSync(p); } catch { continue; }
    if (!st.isFile()) continue;
    segs.push({ p, bytes: st.size, n: m.n, epochMs: 0, mtimeMs: st.mtimeMs });
  }
  return assignSalvageEpochs(segs);
}

// Восстановление задачи по сырым сегментам на диске (web-bot умер/скончался
// mid-записи). Возврат как в finalize, но ok=false если валидного вывода нет;
// ничего не бросает исключениями. ASYNC: finalize не блокирует event-loop.
export async function salvageFromDisk(jobId, cfg, onEvent = () => {}) {
  const jobDir = path.join(cfg.dataDir, "jobs", String(jobId));
  const webmPath = path.join(jobDir, "raw.webm");
  const wavPath = path.join(jobDir, "meeting.wav");
  const mp3Path = path.join(jobDir, "meeting.mp3");
  if (fs.existsSync(webmPath) && fs.statSync(webmPath).size >= MIN_SEGMENT_BYTES) {
    // finalize уже пробегал, но результат мог не дойти до API (web-bot умер
    // между finalize и POST /finished) — отдай пути для повторного finished.
    // Проверяем, что raw.webm реально декодируется: kill между rename и
    // валидацией оставляет недописанный файл, который нельзя считать готовым.
    const duration = await probeDuration(webmPath);
    if (duration > 0) {
      const sizes = {};
      for (const [k, p] of [["webm", webmPath], ["wav", wavPath], ["mp3", mp3Path]])
        if (fs.existsSync(p)) sizes[k] = fs.statSync(p).size;
      return {
        ok: true, already_finalized: true, webm: webmPath,
        wav: fs.existsSync(wavPath) ? wavPath : null,
        mp3: fs.existsSync(mp3Path) ? mp3Path : null,
        duration_s: duration, sizes,
        end_reason: "already_finalized",
      };
    }
    onEvent(ERROR, "raw.webm не декодируется — пересобираю из сырых сегментов");
  }
  const allSegs = rawSegsFromDisk(jobDir);
  if (!allSegs.some((s) => s.bytes >= MIN_SEGMENT_BYTES)) {
    return { ok: false, fail_reason: "no_raw_segments" };
  }
  // При crash-е joinedAt/browserTotal теряются и обе проверки потерь (wall-clock
  // и байты браузера) молчат. Восстанавливаем ориентир по mtime сырых сегментов:
  // разброс mtime ≈ длительность записи на диске.
  //
  // Собираем и оцениваем только текущий процесс записи (последний сгусток mtime,
  // audit 28ac08e): suspect-записи СОХРАНЯЮТ raw.* надолго, и при повторной
  // записи в тот же каталог старые leftover-ы (a) раздувают wall-clock оценку
  // до ложного дефицита — сырьё тогда никогда не удалялось бы как
  // «отработанное», и (b) клеились бы в amix с новым процессом (epoch по байтам
  // считается с 0, два прохода наложились бы друг на друга). Старые файлы
  // остаются на диске нетронутыми для ручной сборки.
  const segs = currentRunSegs(allSegs).filter((s) => s.bytes >= MIN_SEGMENT_BYTES);
  if (!segs.length)
    return { ok: false, fail_reason: "no_raw_segments" };
  // эпоха пересчитывается заново по отфильтрованному набору: аккумуляция
  // rawSegsFromDisk считала сдвиг от старых leftover-ов, а между проходами
  // эпохи не соединены. Кластеризация та же: параллельные окна делят эпоху.
  assignSalvageEpochs(segs);
  const mt = segs.map((s) => s.mtimeMs).filter((t) => Number.isFinite(t));
  const state = { joinedAt: null, browserTotal: {} };
  if (mt.length > 1 && Math.max(...mt) > Math.min(...mt))
    state.wallClockEstimateS = (Math.max(...mt) - Math.min(...mt)) / 1000;
  try {
    const res = await finalize(jobId, segs, webmPath, wavPath, mp3Path,
      state, { reason: "salvaged" }, onEvent);
    const good = fs.existsSync(webmPath) && fs.statSync(webmPath).size > MIN_SEGMENT_BYTES;
    return { ...res, ok: good };
  } catch (e) {
    onEvent(ERROR, `salvage: ${String(e.message).slice(0, 160)}`);
    return { ok: false, fail_reason: "salvage_error", error: String(e.message) };
  }
}


export function salvageFailure(res) {
  // Любой неуспешный salvage с причиной должен быть виден оператору и
  // завершать job. Раньше no_output молча игнорировался: job вечно висел
  // в recording, watchdog каждые 20 минут повторял попытку.
  if (!res || res.ok) return null;
  const reason = res.fail_reason || "salvage_error";
  if (reason === "no_raw_segments") {
    return {
      status: "failed",
      fail_reason: "recording_lost",
      error: "ни сырых сегментов, ни финальной записи на диске нет",
    };
  }
  return {
    status: "failed",
    fail_reason: reason,
    error: res.error || `salvage: ${reason}`,
  };
}

