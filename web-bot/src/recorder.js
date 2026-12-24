// Запись встречи Zoom через веб-клиент.
// Техника по разделу 3 ТЗ: патч RTCPeerConnection до навигации, микширование
// удалённых аудиодорожек в AudioContext, MediaRecorder(opus/webm), выкачивание
// чанков каждые 5 с, проверка состояний страницы.
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";
import { apiHeaders, apiTimeoutMs, metaRetryDelayMs } from "./config.js";
import { joinUrlFromMeta, classifyTextInput } from "./join_form.js";
import { createLogger } from "./log.js";
import {
  decideSilence, shouldAskConfirmEnd, shouldAlertSilence,
} from "./silence.js";
import { durationDeadlineMs, joinDeadlineMs } from "./deadline.js";
import { roomHoldUntilMs } from "./room_hold.js";
import { segKey, MIN_SEGMENT_BYTES } from "./seg_key.js";
import { finalize } from "./salvage.js";
import { chunkWritePlan, shouldAbortWait, writeAllSync } from "./record_guard.js";
import { withTimeout } from "./async_guard.js";
import { clearPreviousRaw } from "./artifact_gc.js";
import { redactUrl, redactText } from "./redact.js";
import { cooldownAllowed } from "./alert_cooldown.js";
import { silenceWavBuffer } from "./silence_wav.js";
import {
  END_CONTROL_SRC, LEAVE_SRCS, LEAVE_DIALOG_SRCS, EXIT_DIALOG_SRCS,
  MIC_CANDIDATE_SRC, MIC_MUTED_SRC, MIC_ACTIVE_SRC, MIC_MUTED_ICON_SRC,
  JOINED_DOM_SEL, NO_AUDIO_SEL, IN_MEETING_SRC, verdictFromSignals,
  ENDED_MEETING_SRC, REMOVED_SRC, WRONG_PASSWORD_SRC,
} from "./zoom_labels.js";
import { freshProfileCopy, profilesRoot, publicVncPort } from "./vnc_manager.js";
import { chromiumEnv } from "./chromium_env.js";
import { aiUiFallback, aiUiObserve, aiConfirmJoined } from "./ui_ai.js";

const log = createLogger("recorder");
const API_TIMEOUT = apiTimeoutMs();
const EVAL_TIMEOUT_MS = 30000;
const ACK_TIMEOUT_MS = 10000;
const STOP_EVAL_TIMEOUT_MS = 5000;

// Fake-audio-device Chrome (fake-device-for-media-stream) генерирует
// периодические бип-ы — их слышат все участники встречи, и они же
// попадают в запись. Подменяем fake-микрофон безмолвным WAV-файлом.
function ensureSilenceWav(dataDir) {
  const p = path.join(dataDir, "silence_mic.wav");
  try {
    if (!fs.existsSync(p) || fs.statSync(p).size <= 44)
      fs.writeFileSync(p, silenceWavBuffer(1, 48000));
    return fs.statSync(p).size > 44 ? p : null;
  } catch (e) {
    log.error("mic: failed to create silent wav:", e.message);
    return null;
  }
}

// Health-check Zoom-сессии: открыть app.zoom.us КОПИЕЙ persistent-profile
// (живой setup-браузер держит базовый профиль — SingletonLock) и проверить,
// не требуется ли login (сессия живая ~2 недели). Возвр. true ok.
export async function healthCheckSession(cfg) {
  const tmpDir = path.join(profilesRoot(), "healthcheck-tmp");
  let ctx;
  try {
    await freshProfileCopy(cfg.zoomProfileDir, tmpDir);
    ctx = await chromium.launchPersistentContext(tmpDir, {
      headless: true,
      // P2-13: браузеру не нужны секреты web-bot (API_TOKEN, REDIS_URL, ...)
      env: chromiumEnv(),
      args: ["--use-fake-device-for-media-stream", "--no-sandbox"],
    });
    const page = await ctx.newPage();
    await page.goto("https://app.zoom.us/wc/home", {
      waitUntil: "domcontentloaded", timeout: 40000,
    });
    const v = await classifyPage(page);
    const ok = v !== "login_required" && v !== "bot_wall";
    if (!ok) log.info("health: zoom session not alive:", v);
    return ok;
  } catch (e) {
    log.error("health: check failed:", e.message);
    return false;
  } finally {
    if (ctx) { try { await withTimeout(ctx.close(), 15000, "ctx.close"); } catch { /* */ } }
    try { fs.rmSync(tmpDir, { recursive: true, force: true }); } catch { /* нет */ }
  }
}

export const EVENT = {
  NAVIGATING: "navigating", PREJOIN: "prejoin", WAITING_ROOM: "waiting_room",
  JOINED: "joined", ENDED: "ended", BOT_WALL: "bot_wall", LOGIN_REQUIRED: "login_required",
  TRACK_ADDED: "track_added", TRACK_REMOVED: "track_removed",
  CHUNKS_SAVED: "chunks_saved", SILENCE: "silence", ROOM_HOLD: "room_hold",
  RELOAD: "reload", ERROR: "error",
};

// Скриншот страницы в момент сбоя: png на общем volume (/data), API заберёт
// путь из POST /status и вложит в письмо. Страница может быть мертва —
// любая ошибка гасится, возвращаем null (письмо уйдёт без картинки).
export async function captureFailureShot(page, jobId, cfg) {
  try {
    const dir = path.join(cfg.dataDir, "failure_screenshots");
    fs.mkdirSync(dir, { recursive: true });
    const p = path.join(dir, `job_${jobId}.png`);
    await page.screenshot({ path: p, type: "png" });
    return fs.existsSync(p) ? p : null;
  } catch {
    return null;
  }
}

// vnc — дескриптор сессии менеджера {display, profileDir, slot, wsPort} | null.
// Если есть — пишем headful на индивидуальном экране (оператор может войти
// через noVNC и пройти капчу); нет — headless на копии профиля (базовый
// держит живой setup-браузер, одновременный launch на нём заблокирован).
export async function launchAndRecord(jobId, cfg, holder, onEvent, vnc = null) {
  const jobDir = path.join(cfg.dataDir, "jobs", String(jobId));
  fs.mkdirSync(jobDir, { recursive: true });
  clearPreviousRaw(jobDir);  // сырые сегменты прошлого прогона (см. artifact_gc)
  let profileDir;
  if (vnc) {
    profileDir = vnc.profileDir;
  } else {
    // Fallback (слотов нет): отдельный путь headless-<id>, что не пересечётся
    // со слотовым job-<id> — иначе `open` экрана в середине headless-записи
    // сдул бы рабочий профиль Chromium (freshProfileCopy -> rmSync).
    profileDir = path.join(profilesRoot(), `headless-${jobId}`);
    try {
      fs.mkdirSync(profilesRoot(), { recursive: true });
      await freshProfileCopy(cfg.zoomProfileDir, profileDir);
    } catch (e) {
      // Раньше при этом деградировали на cfg.zoomProfileDir: снимали
      // SingletonLock и запускали ВТОРОЙ Chromium на том же базовом профиле,
      // где уже жил setup-браузер (vnc_manager). Два Chromium на одном
      // профиле = коррапт профиля (потеря Zoom-логина всей системы).
      // Без тихой деградации: фейлим задачу, данные записи ещё
      // не начались, postStatus('failed') разберётся.
      log.error(`job ${jobId}: profile copy:`, e.message);
      return { ok: false, fail_reason: "profile_copy_failed",
               error: `не удалось создать копию профиля для headless-записи: ${e.message}. Базовый профиль занят setup-браузером; перезапустите setup-браузер или освободите диск.`,
               screenshot_path: null };
    }
  }
  const webmPath = path.join(jobDir, "raw.webm");
  const wavPath = path.join(jobDir, "meeting.wav");
  const mp3Path = path.join(jobDir, "meeting.mp3");

  // Fake-audio-device Chrome генерирует периодические бип-ы (громкие щелчки
  // слышат все участники). Заменяем его безмолвным файлом: Chrome
  // циклично повторяет его по кругу как микрофонный образец.
  const silenceWav = ensureSilenceWav(cfg.dataDir);
  const fakeArgs = ["--use-fake-device-for-media-stream"];
  if (silenceWav) fakeArgs.push(`--use-file-for-fake-audio-capture=${silenceWav}`);

  // Аудит 12.2026 (H7): запуск браузера, создание страницы, init-скрипты и
  // flushTimer жили ДО try/finally — при сбое старта (OOM-kill, битый
  // профиль, ошибка CDP) ctx.close() и удаление fallback-профиля не
  // выполнялись: на каждый неудачный запуск оставалось висящее дерево
  // Chromium и каталог headless-<id> (для headless pkill по профилю тоже
  // не срабатывал — vnc null). Весь запуск теперь в одном finally вместе
  // с самой записью.
  let ctx = null;
  let flushTimer = null;
  const frameFiles = new Map(); // `${fr}|${docId}|w<W>` -> {n, p, fd, bytes, acked, epochMs}
  // docId (nonce JS-документа страницы) обязателен в ключе: Zoom перезагружает
  // свой фрейм внутри страницы (job 16: на ~13-й минуте); новый контекст по
  // re-arm снова открывал окно 1, но Node по прежнему ключу url|w1 дописывал
  // второй webm-поток в тот же fd — склейка двух EBML-потоков, декдер терял
  // чтение на шве (~13 мин из 2ч18м, job 16). Смена docId = новый сегмент-файл.
  let cleanedUp = false;
  const cleanupAll = async () => {
    if (cleanedUp) return; // идемпотентно: вызов из обоих путей завершения
    cleanedUp = true;
    clearInterval(flushTimer);
    for (const rec of frameFiles.values()) { try { fs.closeSync(rec.fd); } catch { /* already */ } }
    if (ctx) await cleanupContext(ctx, jobId, cfg, onEvent);
    if (!vnc && profileDir !== cfg.zoomProfileDir) {
      // копия fallback-профиля больше не нужна (менеджер слотов не создавался)
      try { fs.rmSync(profileDir, { recursive: true, force: true }); } catch { /* нет */ }
    }
  };
  try {
    ctx = await chromium.launchPersistentContext(profileDir, {
      headless: !(vnc || cfg.headful),
      // P2-13: в процесс Chromium попадает только allowlist-окружение;
      // DISPLAY сессии нужен для headful-запуска под Xvfb.
      env: chromiumEnv({ display: vnc ? vnc.display : undefined }),
      args: [
        ...fakeArgs,
        "--use-fake-ui-for-media-stream",
        "--autoplay-policy=no-user-gesture-required",
        // контейнер работает от непривилегированного mnema (аудит 12.2026):
        // без setuid-sandbox chromium в docker требует --no-sandbox
        "--no-sandbox",
        // аудит 12.2026 (H7): /dev/shm в docker по умолчанию 64 MiB, Chromium
        // использует его под медиаканалы WebRTC — при исчерпании «Target
        // crashed»/SIGBUS роняют боевые рекордеры (setup-браузер в
        // vnc_manager.js был защищён этим флагом с самого начала). С флагом
        // shared memory идёт через /tmp; shm_size в compose — второй эшелон.
        "--disable-dev-shm-usage",
      ],
      permissions: ["microphone"],
      viewport: { width: 1280, height: 800 },
    });
    const page = await ctx.newPage();

    const state = {
      stopRequested: false, stopReason: null, reloads: 0, joinedAt: null,
      lastChunksTs: Date.now(), lastSoundTs: Date.now(),
      lastNavTs: Date.now(), chunksSaved: 0, vnc, endAtMs: null,
      startAtMs: null, durationMaxMin: null,
      hardEndMs: null, holdUntilMs: null, roomHeld: false,
      jobId, confirmAskedTs: null, silenceAlerted: false, browserTotal: {},
      wrongPasswordSeen: false,
      passcodeSeen: false, passcodeResolveTried: false, passcodeAlerted: false,
    };
    holder.requestStop = (reason) => {
      state.stopRequested = true;
      state.stopReason = reason || "stop";
    };
    // stop мог прийти во время запуска браузера (requestStop ещё не был
    // назначен) — сообщение останавливать не должно пропасть
    if (holder.pendingStop) {
      state.stopRequested = true;
      state.stopReason = holder.pendingStop;
    }

    // Если безмолвный WAV создать не удалось, fake-микрофон Chrome бипает —
    // такую дорожку нельзя подмешивать к каналу участников (иначе слышны
    // щелчки). Флаг читает in-page пайплайн при getUserMedia.
    await page.addInitScript((micAudible) => {
      window.__mnemaMicAudible = micAudible;
    }, !!silenceWav);
    await page.addInitScript(INIT_SCRIPT);

    // --- выкачивание чанков каждые N с. Оконный протокол:
    //     окно 0 (до arma, приветствие) ВЫТРАСЫВАЕТСЯ; каждый следующий хлопнул
    //     окно W>=1 (фрейм x окно) пишется в raw.<n>_w<W>.webm эпоха = Date.now
    //     реального rec.start() (running AudioContext + anchor-blip 17.5k 8 ms в
    //     начале). На finalize окна сравниваются adelay+amix — без atrim-ов по
    //     ложным эпохам, которые съедали начало фраз.
    //     Чанки с absolute-offset + ack: на диск пишется в точное место;
    //     при ошибке записи чанки остаются в памяти страницы до повторной
    //     попытки (не теряются), пропуск по памяти заливается нулями.
    const MIN_FREE_BYTES = cfg.minFreeDiskBytes;
    let diskLowAlerted = false;
    function freeBytes() {
      try {
        const s = fs.statfsSync(jobDir);
        return s.bavail * s.bsize;
      } catch { return Infinity; }
    }
    let recording = false;
    let frameSeq = 0;
    const ensureSegFor = (fr, w, docId) => {
      const key = segKey(fr.url(), fr.name(), docId, w);
      let rec = frameFiles.get(key);
      if (!rec) {
        const n = frameSeq++;
        const p = path.join(jobDir, `raw.${n}_w${w}.webm`);
        rec = { n, key, p, fd: fs.openSync(p, "w"), bytes: 0, acked: 0 };
        frameFiles.set(key, rec);
      }
      return rec;
    };
    // Запишет вход окна (b64 или gap) в его точное место континуально за
    // rec.acked; возврат новый rec.acked. Бросает при ошибке диска —
    // вызывающий тогда не акает эту границу.
    const writeEntry = (rec, e) => {
      // регион в окно: [e.off, e.off+len). b64-писание — через chunkWritePlan
      // (пропуск перед ним заливается нулями, overlap отсекается);
      // gap — просто заливаем всё, чего не хватает до конца региона.
      const total = e.off + e.len;
      if (rec.acked >= total) return rec.acked; // уже на диске (повторный drain)
      let zerosBytes = 0;
      let payload = Buffer.alloc(0);
      if (e.gap) {
        zerosBytes = total - rec.acked;
      } else {
        const plan = chunkWritePlan(rec.acked, e.off, e.len);
        if (!plan) return rec.acked;
        zerosBytes = plan.zeros;
        if (e.b64) payload = Buffer.from(e.b64, "base64").subarray(plan.sliceFrom);
      }
      if (zerosBytes > 0) writeAllSync(rec.fd, Buffer.alloc(zerosBytes), rec.acked);
      if (payload.length > 0) writeAllSync(rec.fd, payload, rec.acked + zerosBytes);
      const added = zerosBytes + payload.length;
      rec.acked += added;
      rec.bytes += added;
      state.chunksSaved += added;
      if (e.gap && zerosBytes > 0 && !rec.gapAlerted) {
        rec.gapAlerted = true;
        onEvent(EVENT.ERROR, `в ${path.basename(rec.p)} залит пропуск ${zerosBytes} б: страница потеряла чанки из памяти (не записанными на диск раньше) — в этом месте аудио нет`);
      }
      return rec.acked;
    };
    let flushing = false;
    flushTimer = setInterval(async () => {
      if (!recording) return;
      // re-entrancy: если предыдущий flush ещё идёт (много фреймов,
      // большой payload, занятая страница) — пропустить тик, а не дренить
      // те же неаканные чанки параллельно (двойная CDP-сериализация,
      // сгоны ack-границ, дубли в chunksSaved)
      if (flushing) return;
      flushing = true;
      let gotAny = false;
      try {
        let tracks = 0;
        const statuses = await Promise.all(page.frames().map(async (fr) => {
          const st = await withTimeout(fr.evaluate(() => {
            // после reload новый контекст не armed — re-arm (окно 1 с новой эпохой)
            if (window.__mnemaDrain && !window.__mnemaGlobalArm && window.__mnemaArm) {
              try { window.__mnemaArm(); } catch (e) { /* */ }
            }
            if (!window.__mnemaDrain) return null;
            // самодиагностика: MediaRecorder умер/AudioContext заснул — оживляем
            // до выкачки, чтобы этой же папкой не пропало больше
            let revived = false;
            try { revived = !!(window.__mnemaReviveIfStalled && window.__mnemaReviveIfStalled()); }
            catch (e) { /* */ }
            const d = window.__mnemaDrain();
            const s = window.__mnemaStatus ? window.__mnemaStatus() : {};
            return { d, s, revived };
          }), EVAL_TIMEOUT_MS, "flush").catch(() => null);
          return { fr, st };
        }));
        for (const { fr, st } of statuses) {
          if (!st || !st.d || !st.d.wins) continue;
          if (st.revived) {
            // rate-limit: если revive не может оживить пайплайн (ctx в вечном
            // resume) — не спамить каждый flush
            const dk = `${fr.url()}|${st.d.docId || ""}`;
            const last = (flushTimer.revivedTs = flushTimer.revivedTs || new Map()).get(dk) || 0;
            if (Date.now() - last > 120000) {
              flushTimer.revivedTs.set(dk, Date.now());
              onEvent("recorder_revived", "MediaRecorder/AudioContext были мертвы — попытка рестарта записи");
            }
          }
          if (st.s && (st.s.unackedBytes || 0) > 16_000_000 && flushTimer.unAcked !== 1) {
            flushTimer.unAcked = 1;
            onEvent(EVENT.ERROR, `в памяти страницы ${Math.round(st.s.unackedBytes / 1e6)} МБ незаписанного аудио — диск недоступен?`);
          } else if (st.s && (st.s.unackedBytes || 0) < 4_000_000) {
            flushTimer.unAcked = 0;
          }
          // сколько вбросила страница (накопительно с загрузки документа) — для
          // сверки с записанными байтами в finalize (потери между drain-ами)
          if (st.d.total) state.browserTotal[`${fr.url()}|${st.d.docId || ""}`] = st.d.total;
          for (const [wStr, entries] of Object.entries(st.d.wins)) {
            const w = parseInt(wStr, 10);
            if (!w || !entries || !entries.length) continue; // окно 0 (pre-arm) - в корзинку
            const rec = ensureSegFor(fr, w, st.d.docId);
            if (rec.epochMs === undefined)
              rec.epochMs = (st.d.epochs && st.d.epochs[w]) || Date.now();
            let ackTo = 0, err = null;
            for (const e of entries) {
              try {
                ackTo = writeEntry(rec, e);
                gotAny = true;
              } catch (e2) {
                err = e2;
                break; // это окно в этом flush-е дальше не пишем; чанки остаются в памяти
              }
            }
            // ack только успешно записанное; в случае ошибки страница
            // хранит остальное до следующего flush-а
            try {
              await withTimeout(fr.evaluate(({ w, upTo }) => {
                try { window.__mnemaAck && window.__mnemaAck({ [w]: upTo }); } catch (e) { /* */ }
              }, { w, upTo: ackTo }), ACK_TIMEOUT_MS, "ack").catch(() => {});
            } catch { /* */ }
            if (err) {
              onEvent(EVENT.ERROR, `запись ${path.basename(rec.p)}: ${err.message.slice(0, 140)} — чанки остаются в памяти страницы`);
            }
          }
          if (st.s && st.s.tracks > tracks) tracks = st.s.tracks;
        }
        if (gotAny) state.lastChunksTs = Date.now();
        state.liveTracks = tracks;
        const free = freeBytes();
        if (free < MIN_FREE_BYTES) {
          if (!diskLowAlerted) {
            diskLowAlerted = true;
            onEvent(EVENT.ERROR, `свободно на томе записи ${Math.round(free / 1e6)} МБ (< ${Math.round(MIN_FREE_BYTES / 1e6)}) — запись вот-вот упадёт, освободите /data`);
            fetch(`${process.env.API_URL || "http://api:8000"}/api/alert`, {
              method: "POST", headers: apiHeaders(),
              signal: AbortSignal.timeout(API_TIMEOUT),
              body: JSON.stringify({ subject: "Диск web-bot почти заполнен",
                body: `Осталось ${Math.round(free / 1e6)} МБ на томе /data. Запись встреч останавливается при переполнении — очистите архив задач.`,
                dedup_key: "disk_low" }),
            }).catch(() => {});
          }
        } else if (free > MIN_FREE_BYTES * 2) diskLowAlerted = false;
        if (tracks > 0 && (flushTimer.counter = (flushTimer.counter || 0) + 1) % 6 === 0)
          onEvent(EVENT.TRACK_ADDED, `активных дорожек: ${tracks}`);
        if (gotAny && (flushTimer.saved = (flushTimer.saved || 0) + 1) % 12 === 0)
          onEvent(EVENT.CHUNKS_SAVED, `сохранено байт: ${state.chunksSaved}`);
      } catch (e) {
        onEvent(EVENT.ERROR, `flush: ${e.message}`);
      } finally {
        flushing = false;
      }
    }, cfg.chunkFlushMs);

    // Отдача накопленного из всех пайплайнов на диск (route по окнам, окно 0 в
    // корзинку). Идемпотентно: повторный drain без ack даёт те же чанки.
    async function drainAllFrames() {
      let got = false;
      for (const fr of page.frames()) {
        try {
          const d = await withTimeout(fr.evaluate(() =>
            window.__mnemaDrain ? window.__mnemaDrain() : null),
            EVAL_TIMEOUT_MS, "drain").catch(() => null);
          if (!d || !d.wins) continue;
          for (const [wStr, entries] of Object.entries(d.wins)) {
            const w = parseInt(wStr, 10);
            if (!w || !entries || !entries.length) continue;
            const rec = ensureSegFor(fr, w, d.docId);
            if (rec.epochMs === undefined)
              rec.epochMs = (d.epochs && d.epochs[w]) || Date.now();
            let ackTo = 0;
            for (const e of entries) {
              try { ackTo = writeEntry(rec, e); got = true; } catch { break; }
            }
            await withTimeout(fr.evaluate(({ w: wN, upTo }) => {
              try { window.__mnemaAck && window.__mnemaAck({ [wN]: upTo }); } catch (e) { /* */ }
            }, { w, upTo: ackTo }), ACK_TIMEOUT_MS, "ack").catch(() => {});
          }
        } catch { /* страница уже могла утонуть */ }
      }
      if (got) state.lastChunksTs = Date.now();
      return got;
    }

    // Перед graceful-выходом: штатно остановить MediaRecorder (rec.stop()
    // сбрасывает накопленный last-chunk в ondataavailable) и сдренить на диск,
    // пока страница Zoom ещё жива. Иначе Leave обрывает поток на полуслове
    // (нечитаемый хвост последнего raw.<n>_w<W>.webm), а native teardown
    // mediastream под живым MediaRecorder/AudioContext ронял node в libc
    // (job 41/44: SIGSEGV за 0.3 s после «ручное запрещение»).
    state.stopRecorders = async function () {
      if (state.recordersStopped) return; // повтор безопасен и бесплатен
      state.recordersStopped = true;
      // маркер и для новых документов: если Zoom перегрузит фрейм во время
      // выхода, новый пайплайн рождается уже остановленным
      await page.addInitScript(() => { window.__mnemaStopped = true; }).catch(() => {});
      await Promise.allSettled(page.frames().map((fr) =>
        withTimeout(fr.evaluate(() => {
          try { window.__mnemaStopAll && window.__mnemaStopAll(); } catch (e) { /* */ }
        }), STOP_EVAL_TIMEOUT_MS, "stopAll").catch(() => {})));
      // досборка b64 последнего чанка (arrayBuffer()->then асинхронна)
      await new Promise((r) => setTimeout(r, 1500));
      await drainAllFrames();
    };

    const attemptRes = await joinMeeting(page, cfg, state, onEvent, jobId);
    if (!attemptRes.ok) {
      const screenshot_path = await captureFailureShot(page, jobId, cfg);
      return { ok: false, fail_reason: attemptRes.reason, error: attemptRes.error,
               screenshot_path };
    }
    state.joinedAt = Date.now();
    // тулбар скрыт до движения мыши — без этого микрофон/кнопки НЕ видимы UI
    await wakeUi(page, onEvent);
    // если Zoom показал баннер "Подключить аудио" (аудио не сразу) —
    // подключаем маршрут, иначе запись будет без звука.
    await ensureAudioRoute(page, cfg, onEvent);

    // Аудио-объявление сыграет ДО записи: pre-arm окно 0 в каждом
    // фрейме вытрясывается; после окончания фразы __mnemaArm открывает
    // окно 1 (настоящая запись) с точной эпохой rec.start().
    // ANNOUNCE_ENABLED=0 — анонс пропускается (окно 0 всё равно вытрясывается).
    if (cfg.announceEnabled) {
      await playAnnouncement(page, cfg, onEvent);
    } else {
      onEvent("announce", "анонс выключен (ANNOUNCE_ENABLED=0) — пропуск");
    }
    // приветствие сыграно — выключаем микрофон, чтобы фейк-микрофон
    // не шумел в конференции до конца записи.
    await muteMicrophone(page, cfg, onEvent);
    for (const fr of page.frames()) {
      await withTimeout(fr.evaluate(() => {
        try { if (window.__mnemaArm) window.__mnemaArm(); } catch (e) { /* */ }
      }), STOP_EVAL_TIMEOUT_MS, "arm").catch(() => {});
    }
    recording = true;
    state.lastChunksTs = Date.now();
    state.lastSoundTs = Date.now();
    // Жёсткий лимит job.duration_max_min (P2-10): стоп не позже
    // start_at + duration, а если end_at раньше — по end_at. 0/пусто —
    // лимита нет (end_at остаётся мягким: выход по тишине после окончания).
    // Плановое окончание end_at — мягкая граница автовыхода по тишине:
    // до него бот не выходит сам (даже при длительной тишине), после него
    // тишина >= silenceEndTimeoutMin разрешает выход. Продолжающийся звук
    // всё равно сбрасывает таймер тишины и позволяет переработку/следующую
    // встречу.
    state.hardEndMs = durationDeadlineMs({
      startMs: state.startAtMs ?? state.joinedAt,
      durationMaxMin: state.durationMaxMin,
      endAtMs: state.endAtMs,
    });
    if (state.hardEndMs !== null) {
      onEvent("duration_limit_armed",
        `лимит длительности ${state.durationMaxMin} мин: запись завершится ` +
        `не позже ${new Date(state.hardEndMs).toISOString()}`);
    }

    // узел конца встречи / тишины / hard-limit
    let end;
    try {
      end = await waitForEnd(page, cfg, state, onEvent);
    } catch (e) {
      onEvent(EVENT.ERROR, `наблюдение прервалось: ${redactText(e.message)}`);
      // страница/браузер закрылись в ходе записи — сохраняем накопленную запись
      end = { reason: "page_closed" };
    }

    // Штатная остановка MediaRecorder на ВСЕХ путях завершения
    // (meeting_ended, max_duration, duration_limit, removed_by_host, drain,
    // page_closed...):
    // rec.stop() сбрасывает последний таймслайн (до 4 с хвоста), и teardown
    // контекста не идёт под живым рекордером — тот самый SIGSEGV job 41/44.
    // manual_leave/silent_leave уже остановили внутри waitForEnd — повтор
    // гасится флагом recordersStopped.
    await state.stopRecorders?.();

    // оставшиеся чанки из всех пайплайнов (route по окнам, окно 0 в корзинку)
    await drainAllFrames();

    // Аудит: recording гасится СРАЗУ после финального drain-а на всех путях
    // завершения (не только silent_leave внутри waitForEnd): иначе flushTimer
    // продолжал тикать во время drain/close/finalize — CDP-evaluate под
    // умирающей страницей, EBADF-запись в уже закрытые fd и новые raw-сегменты
    // посреди сборки микса. Финальный досбор выше уже сделан.
    recording = false;

    if (end.reason === "reload_exhausted") {
      // страница умерла, но часть записи уже на диске — частичная запись
      // лучше нуля: finalize соберёт то, что есть, и мы сообщаем finished
      const segs0 = [...frameFiles.values()].filter((r) => r.bytes > 0);
      if (segs0.some((r) => r.bytes >= MIN_SEGMENT_BYTES)) {
        onEvent(EVENT.ERROR, "страница умерла после всех перезагрузок — собираю запись из сохранённого");
        const screenshot_path = await captureFailureShot(page, jobId, cfg);
        for (const rec of segs0) { try { fs.closeSync(rec.fd); rec.fdClosed = true; } catch { /* */ } }
        const res = await finalize(jobId, segs0, webmPath, wavPath, mp3Path, state,
          { reason: "page_crash_salvaged" }, onEvent);
        res.screenshot_path = screenshot_path;
        return res;
      }
      const screenshot_path = await captureFailureShot(page, jobId, cfg);
      return { ok: false, fail_reason: "page_crash",
               error: "страница умерла после всех перезагрузок", webm: webmPath,
               screenshot_path };
    }
    const segs = [...frameFiles.values()];
    for (const rec of segs) { try { fs.closeSync(rec.fd); } catch { /* */ } }
    return finalize(jobId, segs, webmPath, wavPath, mp3Path, state, end, onEvent);
  } finally {
    await cleanupAll();
  }
}

// ------------------------------------------------------------------ заход
// Опрос классификатора пока что-то не распознано (DOM загружается долго).
// LLM/VLM-подтверждение входа: по скриншоту проверяем, что реально видим
// окно идущей встречи Zoom, а не зал ожидания/капчу/пред-вход. Недоступность
// проверки не блокирует запись; явный отказ модели фиксируется в state.
async function confirmJoinedByLlm(page, cfg, state, onEvent) {
  // Скрытый тулбар Zoom даёт неинформативный prejoin-скриншот — будим UI
  // движением мыши только когда визуальная проверка реально включена.
  if (cfg && cfg.uiAiFallback && cfg.uiAiVerify !== false && cfg.uiAiVision) {
    await wakeUi(page, onEvent);
  }
  if (await aiConfirmJoined(page, cfg, onEvent)) return true;
  state.llmJoinFails = (state.llmJoinFails || 0) + 1;
  onEvent(EVENT.ERROR,
    `LLM не подтвердил окно встречи Zoom по скриншоту (${state.llmJoinFails}/3)`);
  return false;
}

async function pollClassify(page, timeoutMs, intervalMs = 2000) {
  const until = Date.now() + timeoutMs;
  let last = "pending";
  while (Date.now() < until) {
    last = await classifyPage(page);
    if (last !== "pending") return last;
    await page.waitForTimeout(intervalMs);
  }
  return last;
}

// naive-ISO из SQLite без оффсета всегда UTC: Date.parse без Z прочитал
// бы как локальное время. Пустое/битое значение — null.
function metaTsMs(value) {
  if (!value) return null;
  const iso = /Z|[+-]\d{2}:?\d{2}$/.test(value) ? value : value + "Z";
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : null;
}

// duration_max_min приходит из job (ICS/API) как целое; 0/пусто/мусор —
// без лимита (см. deadline.js).
function positiveIntOrNull(value) {
  const n = parseInt(value, 10);
  return Number.isFinite(n) && n > 0 ? n : null;
}

async function joinMeeting(page, cfg, state, onEvent, jobId) {
  const deadlineMs = joinDeadlineMs({
    nowMs: Date.now(), joinDeadlineMin: cfg.joinDeadlineMin,
  });
  // Аудит 12.2026: убран бэкдор MNEMA_JOIN_URL («тестовая фикстура» в боевом
  // коде): переменная появилась бы в env — ВСЕ встречи входили бы по одной
  // фикстуре-ссылке, тихая подмена цели записи. Тесты подменяют fetchJobMeta.
  const meta = await fetchJobMeta(jobId);
  if (!meta) return { ok: false, reason: "meta_unavailable", error: "нет меты встречи" };
  state.pwd = meta.pwd || null;
  state.startAtMs = metaTsMs(meta.start_at);
  state.endAtMs = metaTsMs(meta.end_at);
  state.durationMaxMin = positiveIntOrNull(meta.duration_max_min);
  const joinUrl = joinUrlFromMeta(cfg, meta);
  onEvent(EVENT.NAVIGATING, "переход по ссылке входа");

  let navigated = false;
  while (Date.now() < deadlineMs && !state.stopRequested) {
    if (!navigated) {
      try {
        await page.goto(joinUrl, { waitUntil: "domcontentloaded", timeout: 45000 });
        navigated = true;
      } catch (e) {
        onEvent(EVENT.ERROR, `goto: ${redactText(e.message)}`);
        await page.waitForTimeout(5000);
        continue;
      }
    }

    const verdict = await pollClassify(page, 12000, 2000);
    if (verdict === "bot_wall") {
      onEvent(EVENT.BOT_WALL, "Automated bots aren't allowed");
      return { ok: false, reason: "zoom_requires_rtms",
               error: "анти-бот-стена (только через приложение Zoom) на стороне ведущего" };
    }
    if (verdict === "login_required") {
      onEvent(EVENT.LOGIN_REQUIRED, "редирект на Sign in");
      return { ok: false, reason: "auth_session_missing",
               error: "сессия Zoom в профиле не живая" };
    }
    if (verdict === "waiting_room") {
      onEvent(EVENT.WAITING_ROOM, "ожидание ведущего");
      // host выпускает Mnema вручную; ждём до deadline
      if (await waitForLeaveButton(page, deadlineMs, onEvent, state)) {
        if (await confirmJoinedByLlm(page, cfg, state, onEvent)) {
          onEvent(EVENT.JOINED, "из комнаты ожидания (подтверждено LLM)");
          return { ok: true };
        }
        if ((state.llmJoinFails || 0) >= 3) {
          return { ok: false, reason: "llm_screen_mismatch",
                   error: "LLM/VLM не подтвердил окно встречи Zoom по скриншоту" };
        }
        await page.waitForTimeout(2000);
        continue;
      }
      if (state.stopRequested)
        return { ok: false, reason: "cancelled", error: "остановлено вручную" };
      return { ok: false, reason: "waiting_room_stuck",
               error: "ведущий не выпустил из комнаты ожидания" };
    }
    if (verdict === "meeting_ended") {
      return { ok: false, reason: "not_started", error: "встреча уже завершилась" };
    }
    if (verdict === "passcode_required" && !state.pwd) {
      // Zoom просит пароль встречи, которого у нас нет. Пробуем один раз
      // дозапросить join-info: api мог подобрать сохранённый пресет по самой
      // встрече (число/PMN) и вернуть его ссылку+пароль (job 65).
      if (!state.passcodeSeen) {
        state.passcodeSeen = true;
        onEvent("join_passcode_required", "Zoom просит пароль встречи");
      }
      if (!state.passcodeResolveTried) {
        state.passcodeResolveTried = true;
        const meta2 = await fetchJobMeta(jobId);
        const nextUrl = meta2 ? joinUrlFromMeta(cfg, meta2) : null;
        if (meta2 && meta2.pwd) state.pwd = meta2.pwd;
        if (nextUrl && nextUrl !== joinUrl) {
          onEvent("join_passcode_required",
            "найдена сохранённая ссылка с паролем — повторный вход");
          joinUrl = nextUrl;
          navigated = false;
          continue;
        }
      }
      // Пароля нет: заполняем имя (Join с пустым паролем не жмём) и просим
      // человека ввести passcode через живой noVNC-экран.
      await fillNameOnly(page, cfg, onEvent);
      await requestPasscodeHelp(cfg, state.vnc, jobId, onEvent, state);
      if (await waitForLeaveOrCaptcha(page, deadlineMs, cfg, onEvent,
                                      state.vnc, jobId, state)) {
        if (await confirmJoinedByLlm(page, cfg, state, onEvent)) {
          onEvent(EVENT.JOINED, "с экрана пароля после помощи оператора (подтверждено LLM)");
          return { ok: true };
        }
        if ((state.llmJoinFails || 0) >= 3) {
          return { ok: false, reason: "llm_screen_mismatch",
                   error: "LLM/VLM не подтвердил окно встречи Zoom по скриншоту" };
        }
        continue;
      }
      continue;
    }
    if (verdict === "prejoin" || verdict === "wrong_password" ||
        (verdict === "passcode_required" && state.pwd)) {
      if (verdict === "wrong_password") state.wrongPasswordSeen = true;
      onEvent(EVENT.PREJOIN, verdict === "wrong_password"
        ? "Zoom: неверный пароль — жду оператора"
        : verdict === "passcode_required"
          ? "поле пароля — ввожу сохранённый код"
          : "имя + Join");
      // Визуальная проверка «всё штатно» до стандартных кликов: VLM смотрит
      // скриншот pre-join и сообщает, если видит капчу/ошибку/не тот экран.
      const pre = await aiUiObserve(page, cfg, { expectation: "prejoin" }, onEvent);
      if (pre.checked && !pre.ok) {
        onEvent(EVENT.ERROR,
          `LLM: pre-join экран не штатный (state=${pre.state || "unknown"})` +
          (pre.reason ? ` — ${String(pre.reason).slice(0, 160)}` : ""));
      }
      await fillNameAndJoin(page, cfg, onEvent, state);
      // reCAPTCHA/неверный пароль: решает только человек (§12). Ждём
      // ручной проход через noVNC (MAX CAPTCHA_WAIT_MIN), без автоматики.
      if (await waitForLeaveOrCaptcha(page, deadlineMs, cfg, onEvent, state.vnc, jobId, state)) {
        if (await confirmJoinedByLlm(page, cfg, state, onEvent)) {
          onEvent(EVENT.JOINED, "с пред-join экрана (подтверждено LLM)");
          return { ok: true };
        }
        if ((state.llmJoinFails || 0) >= 3) {
          return { ok: false, reason: "llm_screen_mismatch",
                   error: "LLM/VLM не подтвердил окно встречи Zoom по скриншоту" };
        }
        await page.waitForTimeout(2000);
        continue;
      }
      continue; // ещё раз проитерировать и попытаться
    }
    if (verdict === "joined") {
      if (await confirmJoinedByLlm(page, cfg, state, onEvent)) {
        onEvent(EVENT.JOINED, "уже в зоне (подтверждено LLM)");
        return { ok: true };
      }
      if ((state.llmJoinFails || 0) >= 3) {
        return { ok: false, reason: "llm_screen_mismatch",
                 error: "LLM/VLM не подтвердил окно встречи Zoom по скриншоту" };
      }
      await page.waitForTimeout(2000);
      continue;
    }
    // pending: возможно мы уже в зале, но тулбар скрыт — будим UI и
    // переклассифицируем; если 1.5 min без изменений — один reload для страховки
    if (await classifyJoined(page, onEvent)) {
      if (await confirmJoinedByLlm(page, cfg, state, onEvent)) {
        onEvent(EVENT.JOINED, "в зоне после пробуждения тулбара (подтверждено LLM)");
        return { ok: true };
      }
      if ((state.llmJoinFails || 0) >= 3) {
        return { ok: false, reason: "llm_screen_mismatch",
                 error: "LLM/VLM не подтвердил окно встречи Zoom по скриншоту" };
      }
      await page.waitForTimeout(2000);
      continue;
    }
    if (Date.now() - state.lastNavTs > 90000) {
      onEvent(EVENT.RELOAD, "зависший pending — перезагрузка");
      navigated = false;
      state.lastNavTs = Date.now();
    }
  }
  const domHint = await dumpPageSummary(page);
  if (state.wrongPasswordSeen) {
    return { ok: false, reason: "wrong_password",
              error: "Zoom отклонил пароль встречи (Incorrect Password) — " +
                     "нужен корректный passcode" +
                     (domHint ? ` | DOM: ${domHint}` : "") };
  }
  return { ok: false, reason: state.stopRequested ? "cancelled" : "not_started",
            error: (state.stopRequested ? "остановлено вручную"
                     : "дедлайн входа истёк") + (domHint ? ` | DOM: ${domHint}` : "") };
}

async function fetchJobMeta(jobId) {
  const API = process.env.API_URL || "http://api:8000";
  const timeoutMs = API_TIMEOUT;
  // Один транзиентный сбой API (restart/под нагрузкой) не должен убивать задачу
  // 'нет меты встречи': до 3 попыток с нарастающей задержкой; 4xx
  // (задача реально нет) — null без retry-я.
  for (let i = 0; ; i++) {
    try {
      const r = await fetch(`${API}/api/jobs/${jobId}/join-info`,
        { headers: apiHeaders(""), signal: AbortSignal.timeout(timeoutMs) });
      if (r.ok) return await r.json(); // {meeting_id, pwd|null}
      if (r.status >= 400 && r.status < 500) return null;
      throw new Error(`join-info -> ${r.status}`);
    } catch {
      const delay = metaRetryDelayMs(i);
      if (delay === null) return null;
      await new Promise((res) => setTimeout(res, delay));
    }
  }
}

// Безопасный выход: после планового окончания звук не измеряется —
// спрашиваем оператора (API отправит письмо: «Завершить» + VNC + скриншот).
// Ошибка не ломает запись — в наступающем цикле пробуем ещё раз.
async function askConfirmEnd(page, cfg, state, onEvent, reason) {
  const API = process.env.API_URL || "http://api:8000";
  state.confirmAskedTs = Date.now();
  const shot = await captureFailureShot(page, state.jobId, cfg);
  onEvent("confirm_end_requested", `${reason} — вопрос оператору (письмо)`);
  try {
    const r = await fetch(`${API}/api/jobs/${state.jobId}/confirm-end`, {
      method: "POST", headers: apiHeaders(),
      signal: AbortSignal.timeout(API_TIMEOUT),
      body: JSON.stringify({ reason, screenshot_path: shot || null }),
    });
    if (!r.ok) {
      state.confirmAskedTs = null; // не дошло — повторим в следующем цикле
      log.error(`confirm-end ${state.jobId} -> ${r.status}`);
    }
  } catch (e) {
    state.confirmAskedTs = null;
    log.error(`confirm-end ${state.jobId}:`, e.message);
  }
}

// Классификатор состояния страницы по нескольким признакам ('хлипкость' DOM).
// Веб-клиент Zoom: /my/... и /j/... открывают заглушку с iframe
// (meetings/iframe.html), где лежат кнопки «Join from browser»/pre-join.
//
// Важно (встреча 40): тулбар созвона скрыт CSS-invisibility (`display:none`
// до наведения мыши), а у скрытых элементов `innerText` пустой и
// `offsetParent === null` — пробы по text/видимости ничего не находили, и
// возл приходил в вечный `pending` при живой записи. Поэтому метку снимаем
// из `aria-label`/`title`/`textContent` (они работают и для скрытых
// нодов) плюс структурные признаки зала по `data-tid`/id, без фильтра видимости.
export async function classifyPage(page) {
  let info;
  try {
    info = {};
    const frames = page.frames();
    for (const fr of frames) {
      const loc = await withTimeout(fr.evaluate(({ endRe, micJoinSel, joinedSel, noAudioSel, inMeetRe, endedRe, removedRe, badPassRe }) => {
        const txt = document.body ? (document.body.textContent || "") : "";
        const has = (s) => txt.toLowerCase().includes(s.toLowerCase());
        const endReObj = new RegExp(endedRe, "i");
        const removedReObj = new RegExp(removedRe, "i");
        // Поле passcode в pre-join Zoom: type=password или имя/aria с passcode.
        // Проверяем ошибку только в этом же фрейме, чтобы чат не давал
        // ложный «неверный пароль».
        const passInput = document.querySelector(
          "input[type='password'], input[name*='passcode' i], " +
          "input[id*='passcode' i], input[aria-label*='passcode' i], " +
          "input[placeholder*='passcode' i], input[name*='pwd' i], input[id*='pwd' i]");
        const passVisible = !!passInput && (
          passInput.offsetParent !== null
          || passInput.getBoundingClientRect().width > 0);
        const dlgSel = ".cbk_dialog, [role=dialog], [role=alertdialog], .modal, [class*='cbk_modal'], [id*='removed']";
        // textContent (не innerText): у скрытого тулбара innerText = ""
        const labelOf = (el) => (
          el.getAttribute("aria-label") || el.getAttribute("title")
          || el.textContent || ""
        ).trim().toLowerCase();
        const btns = [...document.querySelectorAll("button, a, [role=button]")]
          .map(labelOf).filter(Boolean);
        return {
          // Leave (обычная встреча) или End (персональная комната, PMN):
          leaveBtn: btns.some(t => new RegExp(endRe, "i").test(t))
                    || document.querySelector(joinedSel) !== null
                    || btns.some(t => new RegExp(inMeetRe, "i").test(t)),
          joinBrowser: btns.some(t => /join from browser|войти из браузера/.test(t)),
          join: btns.some(t => t === "join" || t === "присоединиться"),
          micJoin: !!document.querySelector(micJoinSel),
          noAudio: !!document.querySelector(noAudioSel),
          botWall: has("automated bots aren't allowed") || has("must use a zoom app") ||
                   has("join requires sign in"),
          signRequired: has("sign in to continue to zoom"),
          waitingRoom: has("please wait for the host to start this meeting") ||
                       has("waiting for the host"),
          ended: has("the meeting has ended") || has("this meeting has ended"),
          badPassword: !!passInput && new RegExp(badPassRe, "i").test(txt),
          // Видимое поле passcode = Zoom просит пароль встречи (job 65).
          passcodePrompt: passVisible,
          // Модаль "This meeting has been ended by host" (job 17): вариант "has
          // BEEN ended" обычного матчера не подпадает, а тулбар с Leave
          // ещё в DOM — ищем диалог в отдельных коротких узлах,
          // чтобы chatter в боковых фреймах не дал ложного сигнала.
          endedDialog: [...document.querySelectorAll(".cbk_dialog, [role=dialog], [role=alertdialog], .modal")]
            .some((el) => {
              const t = (el.textContent || "").toLowerCase();
              return t.length <= 400 && endReObj.test(t);
            }),
          // Модаль "You have been removed ... by the host" (job 40): тулбар
          // с Leave остаётся в DOM, ENDED_MEETING_SRC фразу не ловит —
          // отдельный сигнал, так же ограниченный короткими узлами-диалогами.
          removedDialog: [...document.querySelectorAll(dlgSel)]
            .some((el) => {
              const t = (el.textContent || "").toLowerCase();
              return t.length <= 400 && removedReObj.test(t);
            }),
          captcha: /recaptcha/i.test(document.location.href)
                   || document.querySelector("iframe[src*='recaptcha'], .grecaptcha-badge") !== null
                   || has("protected by recaptcha"),
        };
      }, {
        endRe: END_CONTROL_SRC, micJoinSel: "#join_with_audio_link, #mic-button",
        joinedSel: JOINED_DOM_SEL, noAudioSel: NO_AUDIO_SEL, inMeetRe: IN_MEETING_SRC,
        endedRe: ENDED_MEETING_SRC, removedRe: REMOVED_SRC,
        badPassRe: WRONG_PASSWORD_SRC,
      }), EVAL_TIMEOUT_MS, "classify").catch(() => null);
      if (!loc) continue;
      for (const k of Object.keys(loc)) info[k] = (info[k] || loc[k]);
    }
    if (!Object.keys(info).length) return "pending";
    return verdictFromSignals({
      signRequired: !!info.signRequired, botWall: !!info.botWall,
      ended: !!info.ended, leaveBtn: !!info.leaveBtn, captcha: !!info.captcha,
      waitingRoom: !!info.waitingRoom, joinBrowser: !!info.joinBrowser,
      join: !!info.join, micJoin: !!info.micJoin, endedDialog: !!info.endedDialog,
      removedDialog: !!info.removedDialog, badPassword: !!info.badPassword,
      passcodePrompt: !!info.passcodePrompt,
    });
  } catch (e) {
    return "pending";
  }
}

// Краткий DOM-снимок для диагностики падений not_started (встреча 40):
// по N кнопок на фрейм с надписями, чтобы было видно на чём застопорился вход.
async function dumpPageSummary(page) {
  try {
    const parts = [];
    for (const fr of page.frames().slice(0, 6)) {
      const s = await fr.evaluate(() => {
        const labelOf = (el) => (el.getAttribute("aria-label")
          || el.getAttribute("title") || el.textContent || "").trim().slice(0, 30);
        const btns = [...document.querySelectorAll("button, a, [role=button]")]
          .map(labelOf).filter(Boolean);
        const uniq = [...new Set(btns)].slice(0, 12);
        return uniq.join(", ");
      }).catch(() => "ERR");
      parts.push(`${redactUrl(fr.url()).slice(0, 40)} [${s}]`);
    }
    return (redactUrl(page.url()).slice(0, 50) + " || " +
            parts.join(" || ")).slice(0, 900);
  } catch { return null; }
}

// Zoom скрывает тулбар/панели, пока курсор не двигался над областью созвона
// (встреча 40: кнопки есть в DOM, но UI не обрисован). Посылаем реалистичный
// показ движения мыши через CDP — это относительно безопасно: кликов нет.
async function wakeUi(page, onEvent = () => {}) {
  try {
    const vp = page.viewportSize() || { width: 1280, height: 800 };
    const cx = Math.round(vp.width / 2), cy = Math.round(vp.height / 2);
    await page.mouse.move(cx - 120, cy - 60, { steps: 8 });
    await page.mouse.move(cx, cy + 40, { steps: 8 });
    await page.mouse.move(cx, vp.height - 60, { steps: 12 }); // к нижней панели
    await page.waitForTimeout(700);
    onEvent("wake_ui", "разбудил тулбар движением мыши");
    return true;
  } catch (e) {
    onEvent(EVENT.ERROR, `wake_ui: ${redactText(e.message)}`);
    return false;
  }
}

// «Я в зале» с попыткой разбудить UI: свечение pending бывает только
// из-за скрытого тулбара. Возвр. true/если verdict == joined.
async function classifyJoined(page, onEvent) {
  if (await classifyPage(page) === "joined") return true;
  await wakeUi(page, onEvent);
  return (await classifyPage(page)) === "joined";
}


// Кнопку/поле ищем во ВСЕХ фреймах (веб-клиент Zoom размещается по IFRAME-ам).
// Src — строковый regex (передаётся в getByRole в качестве name re).
async function clickAnyFrame(page, nameRe, waitMs = 3000) {
  const re = nameRe instanceof RegExp ? nameRe : new RegExp(nameRe, "i");
  const until = Date.now() + waitMs;
  while (Date.now() < until) {
    for (const fr of page.frames()) {
      const btn = fr.getByRole("button", { name: re }).first();
      if (await btn.isVisible({ timeout: 500 }).catch(() => false)) {
        await btn.click({ timeout: 5000 }).catch(() => {});
        return true;
      }
      const link = fr.locator("a,div[role=button]").filter({ hasText: re }).first();
      if (await link.isVisible({ timeout: 300 }).catch(() => false)) {
        await link.click({ timeout: 5000 }).catch(() => {});
        return true;
      }
    }
    await page.waitForTimeout(1000);
  }
  return false;
}

async function inputAttrs(inp) {
  return inp.evaluate((el) => ({
    name: el.getAttribute("name") || "",
    id: el.id || "",
    placeholder: el.getAttribute("placeholder") || "",
    ariaLabel: el.getAttribute("aria-label") || "",
    type: (el.getAttribute("type") || "").toLowerCase(),
  })).catch(() => null);
}

// Заполняет поле нужной роли (name/passcode), а не первый input[type=text]:
// на экране «введите код доступа» имя попадало в passcode, и Join уходил
// с неверным паролем.
async function fillJoinField(page, role, value, waitMs = 4000) {
  const until = Date.now() + waitMs;
  while (Date.now() < until) {
    for (const fr of page.frames()) {
      const inputs = fr.locator("input");
      const count = Math.min(await inputs.count().catch(() => 0), 12);
      for (let i = 0; i < count; i++) {
        const inp = inputs.nth(i);
        if (!(await inp.isVisible({ timeout: 250 }).catch(() => false))) continue;
        const attrs = await inputAttrs(inp);
        if (!attrs || classifyTextInput(attrs) !== role) continue;
        await inp.fill(value).catch(() => {});
        return true;
      }
    }
    await page.waitForTimeout(500);
  }
  return false;
}

// Экран имени бывает без name/placeholder — тогда это просто первый видимый
// текстовый input, кроме поля кода доступа.
async function fillFirstPlainField(page, value, waitMs = 2000) {
  const until = Date.now() + waitMs;
  while (Date.now() < until) {
    for (const fr of page.frames()) {
      const inputs = fr.locator("input");
      const count = Math.min(await inputs.count().catch(() => 0), 12);
      for (let i = 0; i < count; i++) {
        const inp = inputs.nth(i);
        if (!(await inp.isVisible({ timeout: 250 }).catch(() => false))) continue;
        const attrs = await inputAttrs(inp);
        if (!attrs || classifyTextInput(attrs) !== "other") continue;
        await inp.fill(value).catch(() => {});
        return true;
      }
    }
    await page.waitForTimeout(500);
  }
  return false;
}

// После включения в созвон Zoom может выкинуть баннер подключения аудио
// (встреча 40): без него звуковой маршрут не подключён и запись пуста.
// Кнопка живёт в главном фрейме по `data-tid`, но не всегда видима без мыши.
async function ensureAudioRoute(page, cfg, onEvent) {
  try {
    if (await clickAnyFrame(page,
      /join( with)?( computer)? audio|войти с компьютер|add audio|добавить аудио/i, 4000)) {
      onEvent("audio_route", "подключил аудиомаршрут по баннеру");
      await page.waitForTimeout(2000);
      return true;
    }
  } catch (e) { /* нет баннера — нормально */ }
  if (cfg && await aiUiFallback(page, cfg, {
    scene: "in_meeting", goal: "audio_route",
  }, onEvent)) {
    onEvent("audio_route", "подключил аудиомаршрут через AI-fallback");
    await page.waitForTimeout(2000);
    return true;
  }
  return false;
}

async function fillNameAndJoin(page, cfg, onEvent, state = {}) {
  try {
    if (!(await clickAnyFrame(page, /accept cookies/i, 2500))) {
      await aiUiFallback(page, cfg, {
        scene: "prejoin", goal: "accept_cookies",
      }, onEvent).catch(() => false);
    }
    // экран «Join meeting» -> «Join from browser»
    if (await clickAnyFrame(page, /join from browser|войти из браузера/i, 4000)) {
      onEvent(EVENT.PREJOIN, "нажат «Join from browser»");
      await page.waitForTimeout(4000);
    } else if (await aiUiFallback(page, cfg, {
      scene: "prejoin", goal: "join_from_browser",
    }, onEvent)) {
      onEvent(EVENT.PREJOIN, "нажат «Join from browser» (AI-fallback)");
      await page.waitForTimeout(4000);
    }
    // pred-join: имя (+ код доступа, если Zoom его всё же спрашивает) + Join
    if (!(await fillJoinField(page, "name", cfg.botName, 2500))) {
      if (!(await fillFirstPlainField(page, cfg.botName, 4000))) {
        if (await aiUiFallback(page, cfg, {
          scene: "prejoin", goal: "fill_name", value: cfg.botName,
        }, onEvent)) {
          onEvent(EVENT.PREJOIN, "поле имени заполнено через AI-fallback");
        }
      }
    }
    if (state.pwd && await fillJoinField(page, "passcode", state.pwd, 1200)) {
      onEvent(EVENT.PREJOIN, "введён код доступа");
    }
    // Важно (этап встреча 41): кнопка Join перекрыта НЕВИДИМЫМ слоем
    // recaptcha-enterprise, поэтому playwright-hit-test не пропускает реальный
    // click (timeout), а предыдущий код воспринял это как успех. Кликаем
    // dispatch-событием напрямую; если капча интерактивна — её пройдёт
    // человек через noVNC (wait даже это и предусматривает).
    if (await clickJoinButton(page)) {
      onEvent(EVENT.PREJOIN, "нажат «Join»");
      await page.waitForTimeout(3000);
    } else if (await aiUiFallback(page, cfg, {
      scene: "prejoin", goal: "join_meeting",
    }, onEvent)) {
      onEvent(EVENT.PREJOIN, "нажат «Join» (AI-fallback)");
      await page.waitForTimeout(3000);
    } else {
      onEvent(EVENT.ERROR, "кнопка Join не найдена/перкрыта — ждём VNC");
      if (!state.joinStuckAlerted) {
        state.joinStuckAlerted = true;
        alertOperator(
          "Автоподключение зависло: кнопка Join перекрыта",
          `Встреча ${state.jobId ?? "?"}: кнопка Join на пред-join экране не найдена ` +
          "или перекрыта слоем reCAPTCHA — автоматический вход невозможен, " +
          (state.vnc
            ? `нужен ручной проход через noVNC :${publicVncPort(cfg, state.vnc.slot)} ` +
              "(или завершить встречу вручную). Автоматизация капчи запрещена (§12)."
            : "индивидуальный VNC-экран недоступен — запись пойдёт headless без входа."),
          `join_stuck:${state.jobId}`, state.jobId ?? null);
      }
    }
    // выбор аудиомаршрута (если выскакивает окно)
    if (await clickAnyFrame(page, /join( with)?( computer)? audio|войти с компьютер/i, 8000)) {
      onEvent(EVENT.PREJOIN, "нажат «Join with computer audio»");
    }
  } catch (e) {
    onEvent(EVENT.ERROR, `fillNameAndJoin: ${redactText(e.message)}`);
  }
}

// Заполняет только имя на экране с паролем: Join не жмём, пока passcode не
// введён человеком (иначе Zoom ругается «Incorrect Password» и спамит Join).
async function fillNameOnly(page, cfg, onEvent) {
  try {
    if (!(await clickAnyFrame(page, /accept cookies/i, 1500))) {
      await aiUiFallback(page, cfg, {
        scene: "prejoin", goal: "accept_cookies",
      }, onEvent).catch(() => false);
    }
    if (await clickAnyFrame(page, /join from browser|войти из браузера/i, 2000)) {
      onEvent(EVENT.PREJOIN, "нажат «Join from browser»");
      await page.waitForTimeout(1500);
    } else if (await aiUiFallback(page, cfg, {
      scene: "prejoin", goal: "join_from_browser",
    }, onEvent)) {
      onEvent(EVENT.PREJOIN, "нажат «Join from browser» (AI-fallback)");
      await page.waitForTimeout(1500);
    }
    if (!(await fillJoinField(page, "name", cfg.botName, 2000))) {
      if (!(await fillFirstPlainField(page, cfg.botName, 2000))) {
        if (await aiUiFallback(page, cfg, {
          scene: "prejoin", goal: "fill_name", value: cfg.botName,
        }, onEvent)) {
          onEvent(EVENT.PREJOIN, "поле имени заполнено через AI-fallback");
        }
      }
    }
  } catch (e) {
    onEvent(EVENT.ERROR, `fillNameOnly: ${redactText(e.message)}`);
  }
}

// Экран кода доступа, а сохранённого пароля нет: сигналим оператору один раз
// и даём ему ввести passcode через живой noVNC (бот продолжит сам).
async function requestPasscodeHelp(cfg, vnc, jobId, onEvent, state) {
  if (state?.passcodeAlerted) return;
  if (state) state.passcodeAlerted = true;
  if (vnc) {
    const portHint = String(publicVncPort(cfg, vnc.slot));
    onEvent("join_passcode_required",
      `Zoom просит код доступа — введите пароль через noVNC :${portHint}`);
    alertOperator("Требуется пароль встречи Zoom",
      `Встреча ${jobId ?? "?"}: Zoom просит код доступа, сохранённого пароля нет. ` +
      `Откройте noVNC :${portHint}, введите пароль и нажмите Join — ` +
      "бот продолжит запись автоматически.",
      "passcode_required", jobId ?? null);
  } else {
    onEvent("join_passcode_required",
      "Zoom просит код доступа, свободного VNC-экрана нет");
    alertOperator("Требуется пароль встречи, VNC-экрана нет",
      `Встреча ${jobId ?? "?"}: Zoom просит код доступа, сохранённого пароля нет ` +
      "и свободного VNC-слота нет — укажите пароль в задаче и перезапустите запись.",
      "passcode_required", jobId ?? null);
  }
}

// Кнопка Join в pred-join экране: ищем button с текстом/aria "Join"
// в любом фрейме, реальный click с коротким таймаутом, при перекрытии —
// dispatch полного цикла (этот обход только для этой кнопки: здесь нам
// нужен сам факт нажатия, а капча-спасает нас от шпиона, а не мы от неё).
async function clickJoinButton(page) {
  const re = /^join$|присоединиться/i;
  const until = Date.now() + 10000;
  while (Date.now() < until) {
    for (const fr of page.frames()) {
      const btn = fr.getByRole("button", { name: re }).first();
      if (!(await btn.isVisible({ timeout: 400 }).catch(() => false))) continue;
      // Locator.setAttribute может отсутствовать в старых версиях Playwright —
      // помечаем через evaluate (есть в этой версии).
      await btn.evaluate((el) => el.setAttribute("data-mnema-join", "1"))
        .catch(() => {});
      let ok = false;
      try { await btn.click({ timeout: 2500 }); ok = true; }
      catch { /* перекрыто recaptcha-слоем */ }
      if (!ok) {
        ok = await fr.evaluate(() => {
          let el = document.querySelector("[data-mnema-join]");
          if (!el) { // метка не прилипла — ищем кнопку сами по тексту/aria
            el = [...document.querySelectorAll("button, a, [role=button]")].find((b) =>
              /^(join|присоединиться)$/i.test((b.getAttribute("aria-label")
                || b.textContent || "").trim()));
          }
          if (!el) return false;
          const r = el.getBoundingClientRect();
          const opts = { bubbles: true, cancelable: true, view: window,
            clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, button: 0 };
          for (const type of ["pointerover", "pointerdown", "pointerup",
                              "mouseover", "mousedown", "mouseup", "click"]) {
            const ev = type.startsWith("pointer")
              ? new PointerEvent(type, { ...opts, pointerId: 1, isPrimary: true })
              : new MouseEvent(type, opts);
            el.dispatchEvent(ev);
          }
          return true;
        }).catch(() => false);
      }
      await fr.evaluate(() => {
        const el = document.querySelector("[data-mnema-join]");
        if (el) el.removeAttribute("data-mnema-join");
      }).catch(() => {});
      if (ok) return true;
    }
    await page.waitForTimeout(1000);
  }
  return false;
}

async function waitForLeaveButton(page, deadlineMs, onEvent = () => {}, state = null) {
  while (!shouldAbortWait(state?.stopRequested, Date.now(), deadlineMs)) {
    if (await classifyJoined(page, onEvent)) return true;
    const v = await classifyPage(page);
    if (v === "bot_wall" || v === "login_required" || v === "meeting_ended") return false;
    await page.waitForTimeout(3000);
  }
  return false;
}

// reCAPTCHA на кнопке Join решает только человек (§12, капча). Ждём
// ручного прохода через индивидуальный noVNC встречи: сигнал + одноразовый
// alert со ссылкой на экранный slot, до CAPTCHA_WAIT_MIN.
// #7: раньше это был вечный latch (`captchaAlerted=true` навсегда): первая
// встреча с капчей глушила алерты всех последующих, и оператор никогда
// не узнавал о новых запросах. Rate-limit (один alert на CAPTCHA_ALERT_COOLDOWN)
// сохраняет замысел anti-flood, но позволяет сигналить снова.
const captchaAlertTs = new Map();
function captchaAlertAllowed(jobId = null) {
  const cooldownMin = parseInt(process.env.CAPTCHA_ALERT_COOLDOWN_MIN || "60", 10);
  const cd = Number.isFinite(cooldownMin) && cooldownMin > 0 ? cooldownMin : 60;
  return cooldownAllowed(captchaAlertTs, jobId == null ? "global" : String(jobId),
                         cd * 60000);
}
async function waitForLeaveOrCaptcha(page, deadlineMs, cfg, onEvent, vnc = null, jobId = null, state = null) {
  const waitMs = (cfg.captchaWaitMin || 15) * 60 * 1000;
  const capUntil = Math.min(deadlineMs, Date.now() + waitMs);
  let sawCaptcha = false;
  let waitingSignaled = false;
  let wrongPasswordSignaled = false;
  while (!shouldAbortWait(state?.stopRequested, Date.now(), capUntil)) {
    const v = await classifyPage(page);
    if (v === "joined") return true;
    if (v === "pending" || v === "prejoin") {
      // тулбар мог оставаться скрытым — будим UI и переклассифицируем
      if (await classifyJoined(page, () => {})) return true;
    }
    // Неверный пароль встречи (job 63): автоматически подобрать passcode
    // нельзя, нужен человек. Сигналим сразу и даём время исправить через
    // живой noVNC-экран (бот продолжит сам, как только Join пройдёт).
    if (v === "wrong_password") {
      if (state) state.wrongPasswordSeen = true;
      if (!wrongPasswordSignaled) {
        wrongPasswordSignaled = true;
        if (vnc) {
          const portHint = String(publicVncPort(cfg, vnc.slot));
          onEvent("join_password_error",
            `Zoom: неверный пароль — введите passcode через noVNC :${portHint}`);
          if (captchaAlertAllowed(jobId))
            alertOperator("Неверный пароль при входе в Zoom",
              `Встреча ${jobId ?? "?"}: Zoom отклонил пароль (Incorrect Password). ` +
              `Откройте noVNC :${portHint}, введите корректный passcode и нажмите Join — ` +
              "бот продолжит запись автоматически.",
              "wrong_password", jobId);
        } else {
          onEvent("join_password_error",
            "Zoom: неверный пароль, индивидуального VNC-экрана нет");
          if (captchaAlertAllowed(jobId))
            alertOperator("Неверный пароль, VNC-экрана нет",
              `Встреча ${jobId ?? "?"}: Zoom отклонил пароль, но свободного VNC-слота нет — ` +
              "исправьте passcode в задаче и перезапустите запись.",
              "wrong_password", jobId);
        }
      }
    }
    // #19: после попытки Join хост мог поставить в waiting-room; это не
    // капча и не терминал, но ждать всё CAPTCHA_WAIT_MIN ещё слепее,
    // чем ждать капчу: сигналить один раз и продолжать (оператор в курсе).
    if (v === "waiting_room") {
      if (!waitingSignaled) {
        waitingSignaled = true;
        onEvent("waiting_room",
          "Zoom: вы в зале ожидания — ведите встречу вручную или отмените");
        if (captchaAlertAllowed(jobId))
          alertOperator("Бот в зале ожидания Zoom",
            "Бот попал в зал ожидания (waiting room) — хост не пускает. " +
            (vnc ? `Запустите его через noVNC :${publicVncPort(cfg, vnc.slot)} ` : "") +
            "или отмените запись. Встреча не начнётся автоматически.",
            "captcha", jobId);
      }
    } else if (v === "captcha") {
      if (!sawCaptcha) {
        sawCaptcha = true;
        if (vnc) {
          const portHint = String(publicVncPort(cfg, vnc.slot));
          onEvent("captcha",
            `reCAPTCHA на Join — нужен ручной проход через noVNC :${portHint}`);
          if (captchaAlertAllowed(jobId)) {
            alertOperator("reCAPTCHA при входе в встречу",
              `Откройте noVNC :${portHint} (Connect) и пройдите капчу в окне Zoom. ` +
              `Автоматизация капчи запрещена (§12).`,
              "captcha", jobId);
          }
        } else {
          // Слотов нет: встреча пишется headless, окна с капчей НИГДЕ — на
          // setup-экране (:8080) её НЕТ. Вслепую отправлять оператора туда —
          // жестоко срезать осмысленность окна CAPTCHA_WAIT_MIN.
          onEvent("captcha",
            "reCAPTCHA на Join, но индивидуальный экран VNC нет (слотов не хватило" +
            " или отказ стека) — запись идёт headless, капчу пройти нечем");
          if (captchaAlertAllowed(jobId)) {
            alertOperator("reCAPTCHA без VNC-экрана",
              "Встреча столкнулась с reCAPTCHA, но свободных VNC-слотов нет " +
              "(или не поднялся дисплей): запись идёт headless и продолжится " +
              "без успеха до истечения CAPTCHA_WAIT_MIN. Освободите слот / перезапустите " +
              "web-bot и загрузите встречу заново. Автоматизация капчи запрещена (§12).",
              "captcha", jobId);
          }
        }
      }
    } else if (sawCaptcha && (v === "bot_wall" || v === "login_required" || v === "meeting_ended")) {
      return false;
    }
    await page.waitForTimeout(3000);
  }
  return false;
}

// ----------------------------------------------------- выключение микрофона
// Кнопка микрофона в тулбаре Zoom лежит в главном фрейме, но реализации/locales
// разные. В персональной комнате (PMN) это <a role="button"> с aria-label
// "Mute my microphone" — его не ловил ни selector `nc-mic-btn`, ни обход
// по `button[aria-label]` (встреча 39: 8x "клик не подтвердился").
// Определяем состояние по двум независимым признакам (aria-label и класс
// иконки), кликаем ИМЕННО найденный элемент (метка data-mnema-mic + dispatch
// полного цикла pointer-/mouse-событий), без торога по чужим элементам.
async function micState(fr, requireVisible = true) {
  const r = await fr.evaluate(({ candRe, mutedRe, activeRe, iconRe, needVis }) => {
    const micRe = new RegExp(candRe, "i");
    const mutedLblRe = new RegExp(mutedRe, "i");
    const activeLblRe = new RegExp(activeRe, "i");
    const mutedIconRe = new RegExp(iconRe, "i");
    const sels = ['[data-tid="mute_mic_button"]', '#mute-microphone-button-text',
      '#mic-button', '.nc-mic-btn', "button[aria-label], a[aria-label], [role=button][aria-label]"];
    const labelOf = (el) => (el.getAttribute("aria-label")
      || el.getAttribute("title") || el.textContent || "").trim().toLowerCase();
    for (const sel of sels) {
      for (const el of document.querySelectorAll(sel)) {
        if (!(el instanceof HTMLElement)) continue;
        if (needVis && !el.offsetParent && !el.getBoundingClientRect().width) continue;
        const icon = el.querySelector('[class*="microphone"], [class*="audio"]');
        const cls = `${el.className} ${icon ? icon.className : ""}`.toLowerCase();
        const label = labelOf(el);
        if (!micRe.test(`${cls} ${label}`)) continue;
        const iconMuted = mutedIconRe.test(cls);
        const labelMuted = mutedLblRe.test(label);
        const labelActive = activeLblRe.test(label);
        const muted = labelMuted && !labelActive ? true
          : labelActive && !labelMuted ? false
          : iconMuted;
        el.setAttribute("data-mnema-mic", "1");
        return { found: true, muted, label: label.slice(0, 40) };
      }
    }
    return { found: false, muted: null, label: "" };
  }, {
    candRe: MIC_CANDIDATE_SRC, mutedRe: MIC_MUTED_SRC,
    activeRe: MIC_ACTIVE_SRC, iconRe: MIC_MUTED_ICON_SRC,
    needVis: requireVisible,
  }).catch(() => ({ found: false, muted: null, label: "" }));
  return r;
}

//dispatch полного цикла на элемент: Zoom-spa реагирует на pointerdown/up,
// простой .click()/el.click() по <a role=button> иногда игнорится.
async function clickMarkedElement(fr, attr) {
  const handle = await fr.$(`[${attr}]`).catch(() => null);
  if (!handle) return false;
  let ok = false;
  try {
    await handle.click({ timeout: 4000 });
    ok = true;
  } catch { /* не стабильно/хлипко — низкий уровень */ }
  if (!ok) {
    ok = await fr.evaluate((a) => {
      const el = document.querySelector(`[${a}]`);
      if (!el) return false;
      const r = el.getBoundingClientRect();
      const opts = { bubbles: true, cancelable: true, view: window,
        clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, button: 0 };
      for (const type of ["pointerover", "pointerenter", "pointerdown", "pointerup",
                          "pointerout", "mouseover", "mousedown", "mouseup", "click"]) {
        const ev = type.startsWith("pointer")
          ? new PointerEvent(type, { ...opts, pointerId: 1, isPrimary: true })
          : new MouseEvent(type, opts);
        el.dispatchEvent(ev);
      }
      return true;
    }, attr).catch(() => false);
  }
  await fr.evaluate((a) => {
    const el = document.querySelector(`[${a}]`);
    if (el) el.removeAttribute(a);
  }, attr).catch(() => {});
  return ok;
}

async function micMutedAnywhere(page) {
  for (const fr of page.frames()) {
    const st = await micState(fr, false);
    if (st.found && st.muted) return true;
  }
  return false;
}

async function muteMicrophone(page, cfg, onEvent) {
  const until = Date.now() + 30000;
  let seenAny = false;
  let aiTried = false;
  while (Date.now() < until) {
    let tried = false;
    // скрытый тулбар: offsetParent === null — разбиваем его мышью
    // перед каждой попыткой, а после двух поражений ищем вовсе без
    // фильтра видимости (dispatch на скрытом уже не работает, но Zoom
    // мог прикрыть панель CSS-классом при активной вебкам-области).
    await wakeUi(page);
    for (const fr of page.frames()) {
      const st = await micState(fr);
      if (st.found) { seenAny = true; } else continue;
      if (st.muted) {
        onEvent("mute", `микрофон уже выключен (${st.label})`);
        return true;
      }
      const clicked = await clickMarkedElement(fr, "data-mnema-mic");
      tried = true;
      await page.waitForTimeout(1500);
      const after = await micState(fr);
      if (after.found && after.muted) {
        onEvent("mute", "микрофон выключен после приветствия");
        return true;
      }
      onEvent("mute", `клик по микрофону не подтвердился (${after.label})` +
        `${clicked ? "" : " — элемент не кликается"} — повтор`);
      if (!aiTried && cfg) {
        aiTried = true;
        if (await aiUiFallback(page, cfg, {
          scene: "in_meeting", goal: "mute_mic",
        }, onEvent, () => micMutedAnywhere(page))) {
          onEvent("mute", "микрофон выключен через AI-fallback");
          return true;
        }
      }
      break; // пробуем в другой раз, не кликаем повторно в этой пассе
    }
    if (!tried && seenAny) {
      // кандидаты есть, но не видимы: кликаем вслепую по первому найденному
      for (const fr of page.frames()) {
        const st = await micState(fr, false);
        if (!st.found) continue;
        if (st.muted) {
          onEvent("mute", `микрофон выключен (скрытый тулбар, ${st.label})`);
          return true;
        }
        const clicked = await clickMarkedElement(fr, "data-mnema-mic");
        await page.waitForTimeout(1500);
        const after = await micState(fr, false);
        if (after.found && after.muted) {
          onEvent("mute", "микрофон выключен по скрытой кнопке");
          return true;
        }
        onEvent("mute", `слепой клик не подтвердился (mic=${st.label}, ` +
          `клик=${clicked ? "да" : "нет"})`);
        break;
      }
    }
    if (!aiTried && !seenAny && cfg) {
      aiTried = true;
      if (await aiUiFallback(page, cfg, {
        scene: "in_meeting", goal: "mute_mic",
      }, onEvent, () => micMutedAnywhere(page))) {
        onEvent("mute", "микрофон выключен через AI-fallback");
        return true;
      }
    }
    await page.waitForTimeout(2000);
  }
  onEvent(EVENT.ERROR, "не удалось выключить микрофон");
  return false;
}

// Прямой SMTP-сигнал через api (не блокирующий): прошу отделить в письмо
// через внутренний endpoint, если есть; иначе — console/notify остановится.
function alertOperator(subject, body, dedupKey = "captcha", jobId = null) {
  const API = process.env.API_URL || "http://api:8000";
  fetch(`${API}/api/alert`, {
    method: "POST", headers: apiHeaders(),
    signal: AbortSignal.timeout(API_TIMEOUT),
    body: JSON.stringify({ subject, body, dedup_key: dedupKey,
                           job_id: jobId ?? null }),
  }).catch((e) => log.error("alert post failed:", e.message));
}

// Диалог второго шага выхода («Leave meeting» / «End meeting for all»):
// обычный click до него не дохватывает (встреча 48/49: шаг 1 'найден',
// но клик не реализовался — Zoom-тумблер реагирует только на dispatch
// полного цикла, как микрофон). Кликаем dispatch по элементу с меткой.
async function dispatchClickByLabel(page, srcs, maxLabelLen = 40, waitMs = 12000) {
  const until = Date.now() + waitMs;
  while (Date.now() < until) {
    for (const fr of page.frames()) {
      const ok = await fr.evaluate(({ srcsStr, maxLen }) => {
        const regs = srcsStr.split("\n").map((s) => new RegExp(s, "i"));
        const labelOf = (el) => (el.getAttribute("aria-label")
          || el.getAttribute("title") || el.textContent || "").trim();
        const tags = ["button", "a", "[role=button]", "[role=menuitem]"];
        const cands = [];
        for (const sel of tags) {
          for (const el of document.querySelectorAll(sel)) {
            const t = labelOf(el);
            if (t && t.length <= maxLen && regs.some((r) => r.test(t))) cands.push(el);
          }
        }
        for (const el of cands) {
          const r = el.getBoundingClientRect();
          if (!r.width || !r.height) continue;
          const opts = { bubbles: true, cancelable: true, view: window,
            clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, button: 0 };
          for (const type of ["pointerover", "pointerenter", "pointerdown",
                              "pointerup", "mouseover", "mousedown", "mouseup", "click"]) {
            const ev = type.startsWith("pointer")
              ? new PointerEvent(type, { ...opts, pointerId: 1, isPrimary: true })
              : new MouseEvent(type, opts);
            el.dispatchEvent(ev);
          }
          return true;
        }
        return false;
      }, { srcsStr: srcs.join("\n"), maxLen: maxLabelLen }).catch(() => false);
      if (ok) return true;
      await page.waitForTimeout(1000);
    }
  }
  return false;
}

async function leaveMeetingGracefully(page, cfg, state, onEvent) {
  let leaveClicked = false;
  let confirmed = false;
  try {
    // шаг 1: красная кнопка "Leave" (скрытый тулбар — сначала разбудить;
    // клик через dispatch: Zoom не реагирует на обычный click)
    await wakeUi(page);
    leaveClicked = await dispatchClickByLabel(page, LEAVE_SRCS, 12, 8000);
    onEvent("leaving", leaveClicked ? "нажата кнопка Leave/End (шаг 1/2)"
                                    : "кнопка Leave/End не найдена");
    if (!leaveClicked && cfg && await aiUiFallback(page, cfg, {
      scene: "in_meeting", goal: "leave_meeting",
    }, onEvent)) {
      leaveClicked = true;
      onEvent("leaving", "нажата кнопка Leave/End через AI-fallback (шаг 1/2)");
    }
    if (leaveClicked) {
      // шаг 2: выскакивает диалог с второй кнопкой «Leave meeting»
      // (для хоста — «End meeting for all»)
      await page.waitForTimeout(1500);
      confirmed = await dispatchClickByLabel(page, LEAVE_DIALOG_SRCS, 40, 12000);
      onEvent("leaving", confirmed ? "подтверждён выход в диалоге (шаг 2/2)"
                                   : "диалог не найден — вторая попытка шага 1");
      if (!confirmed) {
        leaveClicked = await dispatchClickByLabel(page, LEAVE_SRCS, 12, 4000);
        if (leaveClicked) {
          await page.waitForTimeout(1500);
          confirmed = await dispatchClickByLabel(page, LEAVE_DIALOG_SRCS, 40, 8000);
          onEvent("leaving", confirmed ? "подтверждён выход со второй попытки"
                                       : "диалог не подтверждён — закрываем окно");
        }
      }
      if (!confirmed && cfg && await aiUiFallback(page, cfg, {
        scene: "dialog", goal: "confirm_leave",
      }, onEvent)) {
        confirmed = true;
        onEvent("leaving", "выход подтверждён через AI-fallback (шаг 2/2)");
      }
    }
  } catch (e) {
    onEvent(EVENT.ERROR, `leave: ${redactText(e.message)}`);
  }
  // ждём затишья (recorder досбирает оставшиеся чанки) до 10 s
  const quietUntil = Date.now() + 10000;
  while (Date.now() < quietUntil) {
    const silenceS = (Date.now() - state.lastChunksTs) / 1000;
    if (silenceS > 4) break;
    try { await page.waitForTimeout(1000); } catch { break; }
  }
}

// -------------------------------------------------------------- конец записи
async function waitForEnd(page, cfg, state, onEvent) {
  // ОКОН БЕЗ ИЗМЕРЕНИЙ после endAt, при которых спрашиваем оператора (10 s тик)
  const CONFIRM_END_BLIND_WINDOWS = 9;
  const hardMs = cfg.maxDurationMin * 60 * 1000;
  const graceMs = cfg.silenceGraceMin * 60 * 1000;
  const silenceLimitMs = cfg.silenceEndTimeoutMin * 60 * 1000;
  // диагностика (job 14): анализатор мог молчать весь созвон — окна с
  // измерением и перерыв без него выводятся в событие, чтобы инцидент
  // был виден по логу джобы, а не только по разбору "тишины"
  let nullStreak = 0;
  let lastLevelDb = null;
  while (!state.stopRequested) {
    await page.waitForTimeout(10000);
    // принудительный лимит
    if (Date.now() - state.joinedAt > hardMs) {
      onEvent(EVENT.ENDED, "максимальная длительность");
      return { reason: "max_duration" };
    }
    // лимит длительности встречи из job.duration_max_min (P2-10): жёсткий
    // стоп, иначе указанный оператором/календарём лимит не соблюдался
    if (state.hardEndMs !== null && Date.now() >= state.hardEndMs) {
      onEvent(EVENT.ENDED,
        `лимит длительности встречи ${state.durationMaxMin} мин — завершаю запись`);
      return { reason: "duration_limit" };
    }
    if (state.stopRequested) break;
    const v = await classifyPage(page);
    if (v === "meeting_ended") {
      onEvent(EVENT.ENDED, "страница: встреча завершена");
      return { reason: "meeting_ended" };
    }
    if (v === "removed") {
      // хост удалил бота из созвона (job 40): запись с этой секунды пуста —
      // не ждём таймера тишины, выходим сразу и сохраняем собранное.
      // В диалоге есть кнопка Exit — закрываем её, чтобы освободить slot.
      onEvent(EVENT.ENDED, "ведущий удалил бота из встречи — завершение записи");
      const exited = await dispatchClickByLabel(page, EXIT_DIALOG_SRCS, 12, 5000)
        .catch(() => false);
      if (!exited) {
        await aiUiFallback(page, cfg, {
          scene: "dialog", goal: "exit_dialog",
        }, onEvent).catch(() => false);
      }
      return { reason: "removed_by_host" };
    }
    if (v === "pending") {
      // страница могла упасть: проверка живой ли recorder
      const alive = await withTimeout(page.evaluate(() => !!window.__mnemaDrain),
                                      STOP_EVAL_TIMEOUT_MS, "alive")
        .catch(() => false);
      if (!alive) {
        state.reloads++;
        if (state.reloads > cfg.pageReloadRetries) {
          return { reason: "reload_exhausted" };
        }
        onEvent(EVENT.RELOAD, `перезагрузка #${state.reloads}`);
        await page.reload({ waitUntil: "domcontentloaded" }).catch(() => {});
        continue;
      }
    } else {
      state.reloads = 0; // страница живая
    }
    // уровень звука созвона (RMS dBFS) по всем фреймам: макс. из доступных;
    // после грейса без звука >= silenceEndTimeoutMin подряд — автовыход
    let levelDb = null;
    for (const fr of page.frames()) {
      const l = await withTimeout(fr.evaluate(() =>
        window.__mnemaLevel ? window.__mnemaLevel() : null),
        STOP_EVAL_TIMEOUT_MS, "level").catch(() => null);
      if (l !== null && l !== undefined && (levelDb === null || l > levelDb)) levelDb = l;
    }
    if (levelDb === null) {
      nullStreak++;
      // 15 подряд окон без единого измерения (= 150 s) — анализатор/ctx скорее
      // всего умер; сигналим в лог джобы (одно событие на эпизод)
      if (nullStreak === 15) {
        onEvent(EVENT.SILENCE,
          `нет измерений уровня звука ${nullStreak * 10} с подряд — детектор слеп, автовыход по тишине заблокирован`);
      }
    } else {
      if (nullStreak >= 15) {
        onEvent(EVENT.SILENCE, `измерение уровня восстановлено (пик ${levelDb.toFixed(1)} дБ)`);
      }
      nullStreak = 0;
      lastLevelDb = levelDb;
    }
    const nowMs = Date.now();
    const d = decideSilence({
      nowMs, joinedAtMs: state.joinedAt, lastSoundTsMs: state.lastSoundTs,
      levelDb, thresholdDb: cfg.silenceLevelDb, graceMs, silenceMs: silenceLimitMs,
      endAtMs: state.endAtMs,
    });
    state.lastSoundTs = d.lastSoundTs;
    // Удержание в комнате: перед выходом по тишине проверяем, не начинается
    // ли скоро следующая встреча того же Zoom-ID (она могла уже получить
    // failed(room_busy) на prejoin, пока мы ещё в комнате). Если да —
    // остаёмся и ждём её фактического начала, чтобы split забрал её из этой
    // же записи. Решение кэшируется до holdUntil, API зовём только по
    // истечении окна/перехода к следующей встрече.
    if (d.leave && cfg.roomHoldGraceMin > 0
        && (state.holdUntilMs === null || nowMs >= state.holdUntilMs)) {
      const meta = await fetchJobMeta(state.jobId);
      const nextStartMs = meta ? metaTsMs(meta.next_room_start_at) : null;
      state.holdUntilMs = roomHoldUntilMs({
        nowMs, nextStartMs,
        lookaheadMs: cfg.roomHoldLookaheadMin * 60 * 1000,
        graceMs: cfg.roomHoldGraceMin * 60 * 1000,
      });
      if (state.holdUntilMs !== null) {
        state.roomHeld = true;
        onEvent(EVENT.ROOM_HOLD,
          `тишина ${d.silenceMin.toFixed(1)} мин, но следующая встреча этой ` +
          `комнаты в ${new Date(nextStartMs).toISOString()} — остаюсь до ` +
          `${new Date(state.holdUntilMs).toISOString()}`);
      }
    }
    const holdingRoom = d.leave && state.holdUntilMs !== null
      && nowMs < state.holdUntilMs;
    // ранний alert: тишина идёт долго, но встреча могла быть живой —
    // пишем оператору сразу, не дожидаясь автовыхода по endAt, иначе
    // вся встреча потеряется (incident job 56: 29 min тишины).
    // Во время намеренного удержания под следующую встречу не шумим.
    if (!holdingRoom && shouldAlertSilence({
      nowMs, joinedAtMs: state.joinedAt,
      lastSoundTsMs: d.lastSoundTs, levelDb,
      alertMs: cfg.silenceAlertMin * 60 * 1000,
      alreadyAlerted: state.silenceAlerted,
    })) {
      state.silenceAlerted = true;
      onEvent(EVENT.SILENCE,
        `нет звука ${cfg.silenceAlertMin} мин после входа — оповестил оператора`);
      alertOperator("Нет звука во встрече",
        `Встреча ${state.jobId}: уровень звука ниже ${cfg.silenceLevelDb} dBFS ` +
        `уже ${cfg.silenceAlertMin} мин. Возможно, у участников выключены микрофоны ` +
        "или не подключён аудиомаршрут. Бот продолжает запись: проверьте экран " +
        "совещания (noVNC) и попросите участников включить звук — иначе протокол " +
        "останется пустым.",
        `silence:${state.jobId}`, state.jobId);
    }
    // плановое окончание встречи прошло, но звук не измеряется
    // (слепой детектор) — не выходим сами, а спрашиваем оператора
    // (письмо: «Завершить» + VNC + shot)
    if (shouldAskConfirmEnd({ nowMs, endAtMs: state.endAtMs,
                              nullStreak, blindMin: CONFIRM_END_BLIND_WINDOWS,
                              confirmAskedTs: state.confirmAskedTs })) {
      await askConfirmEnd(page, cfg, state, onEvent,
        `уровень звука недоступен ${nullStreak * 10} с после планового окончания встречи — непонятно, идёт ли совещание`);
    }
    if (d.leave && !holdingRoom) {
      const holdNote = state.roomHeld ? " (после удержания в комнате)" : "";
      onEvent(EVENT.ENDED,
        `тишина ${d.silenceMin.toFixed(1)} мин подряд (> ${cfg.silenceEndTimeoutMin}) — автовыход${holdNote}`);
    await state.stopRecorders?.();
    // Аудит 12.2026: флаг гасится СРАЗУ после остановки рекордеров — иначе
    // flushTimer продолжал тикать: каждый неакакнутый чанок после закрытия fd
    // давал EBADF-спам в журнал, а лишние CDP-evaluate шли под тяжёлым
    // ffmpeg-finalize (4 CPU). Финальный досбор делает drainAllFrames ниже.
    recording = false;
      await leaveMeetingGracefully(page, cfg, state, onEvent);
      return { reason: "silent_leave" };
    }
    // тишина: если чанки не идут дольше SILENCE_END_TIMEOUT — проверить стр.
    const silenceMin = (Date.now() - state.lastChunksTs) / 60000;
    if (silenceMin > cfg.silenceEndTimeoutMin) {
      onEvent(EVENT.SILENCE, `без чанков ${silenceMin.toFixed(1)} мин`);
      const v2 = await classifyPage(page);
      if (v2 !== "joined") {
        onEvent(EVENT.ENDED, "тишина + не в зоне");
        return { reason: "silence_then_not_joined" };
      }
      state.lastChunksTs = Date.now(); // если в зоне — продолжаем ждать
    }
  }
  // Ручная остановка: штатно останавливаем рекордеры и дренируем на диск
  // ПРИ ЖИВОМ ZOOM (до Leave), зато что Leave обрывает MediaRecorder на
  // полуслове, а teardown под живым рекордером падал в libc (job 41/44).
  // Затем graceful-выход (Leave -> подтверждение), после чего finalize
  // соберёт запись.
  if (state.stopReason === "manual_leave") {
    await state.stopRecorders?.();
    await leaveMeetingGracefully(page, cfg, state, onEvent);
    onEvent(EVENT.ENDED, "ручное завершение: выход из созвона");
    return { reason: "manual_leave" };
  }
  return { reason: "stopped" };
}


async function cleanupContext(ctx, jobId, cfg, onEvent) {
  try { await withTimeout(ctx.close(), 15000, "ctx.close"); }
  catch (e) { onEvent(EVENT.ERROR, `ctx close: ${redactText(e.message)}`); }
}

// ------------------------------------------------------------- объявление
async function playAnnouncement(page, cfg, onEvent) {
  const wavPath = path.resolve(cfg.announceWav);
  if (!fs.existsSync(wavPath)) {
    onEvent(EVENT.ERROR, "announce.wav не найден — пропуск");
    return;
  }
  const b64 = fs.readFileSync(wavPath).toString("base64");
  // Объявление должно сыграть РОВНО ОДИН РАЗ и только в канал к участникам
  // (micMixer -> Zoom). Фрейм с микшером появляется, когда Zoom вызвал
  // getUserMedia — ждём его до минуты; играть «в запись» нельзя: запись
  // отрезана до конца приветствия, и такой анонс никто не услышит.
  // Повторные встревания других фреймов поглощаются флагом __mnemaAnnPlayed.
  const until = Date.now() + 60000;
  let fired = false;
  while (Date.now() < until && !fired) {
    for (const fr of page.frames()) {
      let res = null;
      try {
        res = await fr.evaluate(async ([data]) => {
          if (window.__mnemaAnnPlayed) return { played: false, already: true, mixer: !!(window.__mnemaStatus && window.__mnemaStatus().micMixer) };
          const st = window.__mnemaStatus ? window.__mnemaStatus() : null;
          if (!st || !st.micMixer) return null; // нет виртуального микрофона — не сигналим
          return window.__mnemaPlayAnnouncement(data);
        }, [b64]).catch(() => null);
      } catch { continue; }
      if (!res) continue;
      if (res.noMixer) continue; // гонка: микшер пропал между status и игрой — ждём дальше
      fired = true;
      if (res.played) {
        onEvent("announce", res.viaMic
          ? "объявление сыграно через виртуальный микрофон"
          : "анонс НЕ сыгран: нет канала к участникам");
      } else if (res.already) {
        onEvent("announce", "объявление уже было сыграно ранее");
      }
      break;
    }
    if (fired) break;
    await page.waitForTimeout(2000);
  }
  if (!fired)
    onEvent("announce", "анонс НЕ сыгран: нет канала к участникам (виртуальный микрофон не подключён)");
}

// ============================================================ INIT SCRIPT
// Впрыскивается до навигации (addInitScript). Патч RTCPeerConnection:
// каждый удалённый аудиотрек -> AudioContext -> микс -> MediaRecorder.
// Протокол: __mnemaDrain() не destructive (чанки с absolute offset по
// окнам + gap-marker), __mnemaAck({w: upTo}) удаляет только записанное
// на диск, __mnemaReviveIfStalled() рестартует мёртвый MediaRecorder /
// заснувший AudioContext (окно W+1 с новой эпохой).
const INIT_SCRIPT = `
(function () {
  window.__mnemaChunks = [];
  window.__mnemaTotal = 0;
  window.__mnemaTracks = 0;
  // Ack-protocol: чанкам присваивается absolute-offset в окне (winTotals[w]).
  // Node читает их не-разрушающе (__mnemaDrain) и пишет на диск,
  // подтверждая только успешно записанное (__mnemaAck). Ожидание записи
  // (ENOSPC/IO) больше не теряет аудио: чанки живут в памяти до ack,
  // повторный drain запишет то же самое идемпотентно. Память ограничена
  // RETENTION_CAP (~70 min при 64 kbps): сверх — давние чанки выдёргиваются,
  // образуя пропуск, который Node заливает нулями и пишет в событие.
  const RETENTION_CAP = 32 * 1024 * 1024;
  const winTotals = {};
  const winAcked = {};
  let retained = 0;
  // nonce документа: Zoom перезагружает фрейм внутри страницы — новый контекст
  // получает новый docId, Node открывает под него отдельный сегмент-файл
  // (иначе второй webm-поток дописывается в тот же fd и склейка нечитаема).
  window.__mnemaDocId = (crypto && crypto.randomUUID) ? crypto.randomUUID()
    : String(Date.now()) + "-" + String(Math.random()).slice(2);
  const OrigPC = window.RTCPeerConnection;
  let ctx = null, dest = null, rec = null;
  // Анализатор на выходе микса всех удалённых дорожек: уровень звука созвона
  // (RMS dBFS) для детектора тишины. Объявление мимо dest (_mnemaLocal) —
  // в уровень не попадает.
  let analyser = null, anaBuf = null;
  // Оконный рекорд: окно 0 — pre-arm (приветствие), по команде __mnemaArm —
  // окно 1, которое и есть настоящая запись. Эпоха окна — Date.now в
  // момент РЕАЛЬНОГО rec.start() при УЖЕ RUNNING AudioContext (раньше эпоха
  // фиксировалась в момент создания пайплайна: пока Zoom не держал gUM,
  // AudioContext висел suspended, и atrim по ложной эпохе съедал начало фразы).
  let win = 0;
  const winEpochs = {};
  window.__mnemaGlobalArm = false;
  // после __mnemaStopAll (перед выходом из созвона) пайплайн больше не
  // возобновляется: startWin/revive/arm гасятся флагом, чтобы teardown
  // Zoom (Leave -> закрытие PC/треков) не ловился рекордером на живых
  // AudioContext/MediaRecorder — это роняло node в libc (job 41/44, SIGSEGV).
  // Маркер сохраняется между документами: Node перед выходом добавляет
  // addInitScript с window.__mnemaStopped = true, а новый документ (reload)
  // уже рождается остановленным — поэтому не перетираем true-на-false.
  window.__mnemaStopped = window.__mnemaStopped === true;

  function startWin() {
    if (window.__mnemaStopped) return;
    if (!ctx) return;
    if (ctx.state === 'suspended') { ctx.resume().then(startWin).catch(() => {}); return; }
    const begin = () => {
      if (window.__mnemaStopped) return;
      win += 1;
      winEpochs[win] = Date.now();
      winTotals[win] = 0;
      const w = win;
      rec = new MediaRecorder(dest.stream, { mimeType: 'audio/webm' });
      rec.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) {
          // offset и размер привязываются СИНХРОННО в порядке видеопотока;
          // b64 досбирается в then (порядок в массиве = порядок off,
          // не-завершённые entries Node видит как b64:null и ждёт)
          const off = winTotals[w];
          winTotals[w] += ev.data.size;
          window.__mnemaTotal += ev.data.size;
          const item = { off, w, len: ev.data.size, b64: null, loaded: false,
                         dropped: false };
          window.__mnemaChunks.push(item);
          ev.data.arrayBuffer().then((ab) => {
            const u8 = new Uint8Array(ab);
            let bin = '';
            const slice = 0x8000;
            for (let i = 0; i < u8.length; i += slice)
              bin += String.fromCharCode.apply(null, u8.subarray(i, i + slice));
            item.b64 = btoa(bin);
            item.loaded = true;
            retained += item.len;
            trimRetention();
          }).catch(() => {
            // blob не прочитался — offset сразу пропущенным (Node
            // заливает нулями), иначе курсор окна встанет навсегда
            item.dropped = true;
          });
        }
      };
      // MediaRecorder может умереть (InvalidStateError / OOM рендерера):
      // без рестарта тихий хвост до конца встречи. останавливаем и
      // открываем новое окно с новой эпохой (finalize склеит по эпохам).
      rec.onerror = () => { try { revive(); } catch (e) { /* */ } };
      rec.onstop = () => { /* штатный stop в startWin/revive — никаких действий */ };
      try { rec.start(4000); } catch (e) { scheduleRevive(); }
    };
    if (rec && rec.state === 'recording') {
      rec.onstop = begin;
      try { rec.stop(); } catch (e) { begin(); }
    } else begin();
  }

  // Retention: при отказах записи на диск чанки набегают в памяти страницы.
  // Сверх капа выдёргиваем самые ранние не ACK-нутые (не ack) — дожжшие
  // данные важнее самого раннего хвоста; пропуск видит Node (нуливая
  // заливка) и дождёт событие.
  function trimRetention() {
    if (retained <= RETENTION_CAP) return;
    const notAcked = window.__mnemaChunks
      .filter((c) => !c.acked && c.b64)
      .sort((a, b) => a.w - b.w || a.off - b.off);
    for (const c of notAcked) {
      if (retained <= RETENTION_CAP) break;
      retained -= c.len;
      // len СОХРАНЯЕМ: по нему drain обозначает пропуск (gap) точного размера;
      // выкинуть только b64
      c.dropped = true;
      c.b64 = null;
    }
  }

  // Revive пайплайна: MediaRecorder умер ли AudioContext заснул, когда окно уже
  // вооружено. Не чаще 60 s: за это время один рестарт уже идёт.
  let reviving = false, lastReviveTs = 0;
  function revive() {
    if (reviving || window.__mnemaStopped || !window.__mnemaGlobalArm || win < 1) return;
    const healthy = rec && rec.state === 'recording' && ctx && ctx.state === 'running';
    if (healthy) return;
    if (ctx && ctx.state === 'closed') return; // новые дорожки пересоздадут пайплайн
    if (ctx && ctx.state === 'suspended') { ctx.resume().catch(() => {}); }
    if (!ctx || !dest) { ensurePipeline(); }
    if (!ctx) return;
    const now = Date.now();
    if (now - lastReviveTs < 5000) return;
    lastReviveTs = now;
    reviving = true;
    const prev = rec;
    if (prev && prev.state === 'recording') {
      try { prev.stop(); } catch (e) { /* уже не пишет */ }
    }
    startWin();
    // reviving снимается после завершения step-resume (если AudioContext
    // заснул — startWin завершится в рекурсии после resume(), но флаг всё равно
    // снижается: повторный сигнал за это время всё равно не нужен)
    setTimeout(() => { reviving = false; }, 10000);
    window.__mnemaRevives = (window.__mnemaRevives || 0) + 1;
  }
  function scheduleRevive() { setTimeout(revive, 0); }
  // Node каждый flush проверяет здоровье пайплайна: умер MediaRecorder или
  // заснул AudioContext при вооружённом окне — рестарт с новым окном.
  window.__mnemaReviveIfStalled = function () {
    if (window.__mnemaStopped) return false;
    if (!window.__mnemaGlobalArm || win < 1) return false;
    const alive = rec && rec.state === 'recording' && ctx && ctx.state === 'running';
    if (!alive) revive();
    return !alive;
  };

  // Остановить пайплайн ПРЕЖДЕ выхода из созвона: rec.stop() сбрасывает
  // накопленный в MediaRecorder last-chunk (он попадает в ondataavailable ->
  // __mnemaChunks и будет отдранен Node), после чего context закрывается.
  // Без этого Leave в Zoom обрывает поток на полуслове и разрывает EBML
  // (нечитаемый хвост raw.<n>_w<W>.webm), а native teardown mediastream
  // под живым MediaRecorder ронял процесс (job 41/44).
  window.__mnemaStopAll = function () {
    window.__mnemaStopped = true;
    try { if (rec && rec.state === 'recording') rec.stop(); } catch (e) { /* */ }
    try { if (ctx && ctx.state !== 'closed') ctx.close(); } catch (e) { /* */ }
    rec = null;
    return true;
  };

  window.__mnemaArm = function () {
    // arm один раз на контекст: если уже пишем окно >=1 — не перезажигать
    if (window.__mnemaStopped) return win;
    if (window.__mnemaGlobalArm) return win;
    window.__mnemaGlobalArm = true;
    startWin();
    return win;
  };

  function ensurePipeline() {
    if (window.__mnemaStopped || ctx) return;
    ctx = new AudioContext();
    dest = ctx.createMediaStreamDestination();
    try {
      analyser = ctx.createAnalyser();
      analyser.fftSize = 2048;
      anaBuf = new Float32Array(analyser.fftSize);
      // анализатор в разведке ПЕРЕД dest, а не листом за ним: dest.connect(analyser)
      // в Chromium бросает "output index (0) exceeds number of outputs (0)"
      // (у MediaStreamDestination нет потягиваемого выхода) — catch гасил
      // ошибку и анализатор был null всю запись, __mnemaLevel всегда null
      // (корень слепоты детектора, job 14/15). Проверено в Chromium контейнера:
      // analyser->dest и пишется, и измеряется.
      analyser.connect(dest);
    } catch (e) { analyser = null; }
    if (window.__mnemaGlobalArm) startWin(); // пайплайн создан после arma (миграция треков)
  }

  // ВИРТУАЛЬНЫЙ МИКРОФОН: вывод getUserMedia подменяется миксом
  // [fake-микрофон + объявление], чтобы фразу слышали участники через
  // штатный канал микрофона Zoom (replaceTrack send-track не срабатывал).
  // Обе аудиодорожки вывода (и fake-микрофон с тишиной, и микс) не идут в
  // запись (_mnemaLocal) — объявление кладём в запись отдельно при игре.
  let micMixerDest = null;
  try {
    const md = navigator.mediaDevices;
    const wrap = (orig) => function (...a) {
      return orig.apply(md, a).then((s) =>
        new Promise((res) => {
          try {
            const inAudio = s.getAudioTracks();
            if (!inAudio.length) return res(s);
            ensurePipeline();
            if (ctx.state === 'suspended') ctx.resume().catch(() => {});
            const mix = ctx.createMediaStreamDestination();
            // Без безмолвного WAV fake-микрофон бипает: в микс участников
            // его не подключаем (иначе щелчки слышны в конференции).
            // Объявление всё равно уходит через micMixerDest.
            if (window.__mnemaMicAudible !== false)
              ctx.createMediaStreamSource(new MediaStream(inAudio)).connect(mix);
            for (const t of mix.stream.getAudioTracks()) t._mnemaLocal = true;
            for (const t of s.getVideoTracks()) t._mnemaLocal = true;
            micMixerDest = mix;
            return res(new MediaStream([...s.getVideoTracks(),
              ...mix.stream.getAudioTracks()]));
          } catch (e) { res(s); }
        }));
    };
    if (md && md.getUserMedia) md.getUserMedia = wrap(md.getUserMedia);
    if (md && md.getDisplayMedia) md.getDisplayMedia = wrap(md.getDisplayMedia);
  } catch (e) { /* нет mediaDevices — ладно */ }

  function attachTrack(track) {
    if (track.kind !== 'audio' || track._mnemaHooked || track._mnemaLocal) return;
    track._mnemaHooked = true;
    ensurePipeline();
    try {
      const src = ctx.createMediaStreamSource(new MediaStream([track]));
      // через анализатор (он перед dest), чтобы микс проходил через него и
      // уровень мерился реальным звуком; нет анализатора — прямо в dest
      src.connect(analyser || dest);
      window.__mnemaTracks++;
    } catch (e) { /* уже подан или недоступно */ }
  }

  function attachStream(stream) {
    try {
      for (const t of (stream && stream.getAudioTracks ? stream.getAudioTracks() : []))
        attachTrack(t);
    } catch (e) { /* */ }
  }

  // Запись аудио идёт через WebAudio: ловимся к созданию источников
  // MediaStream в любом AudioContext (createMediaStreamSource), а также
  // HTMLMediaElement.srcObject — это ловит дорожки даже без событий PC.
  const AC = window.AudioContext || window.webkitAudioContext;
  if (AC) {
    const origCss = AC.prototype.createMediaStreamSource;
    AC.prototype.createMediaStreamSource = function (stream) {
      attachStream(stream);
      return origCss.call(this, stream);
    };
  }
  try {
    const desc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'srcObject');
    if (desc && desc.set) {
      Object.defineProperty(HTMLMediaElement.prototype, 'srcObject', {
        get: desc.get,
        set(v) { if (v) attachStream(v); desc.set.call(this, v); },
      });
    }
  } catch (e) { /* нет дефинитора — ладно */ }

  window.RTCPeerConnection = function (...args) {
    const pc = new OrigPC(...args);
    const origAddTrack = pc.addTrack.bind(pc);
    pc.addTrack = function (track, ...rest) { return origAddTrack(track, ...rest); };
    pc.addEventListener('track', (ev) => {
      if (ev.transceiver && ev.transceiver.direction === 'sendonly') return; // наши не пишем
      attachTrack(ev.track);
    });
    const origOnTrack = Object.getOwnPropertyDescriptor(OrigPC.prototype, 'ontrack');
    Object.defineProperty(pc, 'ontrack', {
      set(fn) { pc.addEventListener('track', fn); },
      get() { return null; },
    });
    return pc;
  };
  window.RTCPeerConnection.prototype = OrigPC.prototype;

  // Выкачка накопленных чанков (НЕ деструктивна: данные удаляются только
  // по __mnemaAck). Возвращает их по окнам (w) с абсолютными смещениями:
  // каждая entry {off, len, b64} или {gap:true, off, len} (пропуск — blob
  // не прочитался/вырван по retention: Node заливает нулями, время не
  // съезжает). По первому непрочнувшемуся (b64 не пришёл) entry в окне
  // drain останавливается — порядок выживший не нарушается.
  window.__mnemaDrain = function () {
    const out = {};
    for (const w of Object.keys(winEpochs)) {
      const e = [];
      const wN = parseInt(w, 10);
      let contig = winAcked[wN] || 0;
      // порядок массива = порядок оффсетов; chunks уже ack-нутые (contig),
      // пропуск перед entry — gap
      for (const c of window.__mnemaChunks) {
        if (c.w !== wN) continue;
        const end = c.off + c.len;
        if (end <= contig) continue; // целиком записан — подтверждается отдельно
        if (c.off > contig) e.push({ gap: true, off: contig, len: c.off - contig });
        contig = end;
        if (!c.loaded && !c.dropped) break; // подожди b64 — дальше не идём
        if (c.dropped) e.push({ gap: true, off: c.off, len: c.len });
        else e.push({ off: c.off, len: c.len, b64: c.b64 });
      }
      if (e.length) out[w] = e;
    }
    return { wins: out, epochs: winEpochs, total: window.__mnemaTotal,
             startMs: winEpochs[win], docId: window.__mnemaDocId };
  };
  // Подтверждение записи: удаляю только то, что уже лежит на диске
  // (off+len <= upTo при успешном flush). winAcked[w] — континуально
  // подтверждённая граница окна (drain от неё считает pocket).
  // Повтор/пропущенные ack безопасны.
  window.__mnemaAck = function (acks) {
    if (!acks) return 0;
    const wasRetained = retained;
    window.__mnemaChunks = window.__mnemaChunks.filter((c) => {
      const upTo = acks[c.w];
      if (upTo === undefined || upTo === null) return true;
      if (c.off + c.len > upTo) return true;
      if (c.loaded && !c.dropped) retained -= c.len;
      winAcked[c.w] = Math.max(winAcked[c.w] || 0, upTo);
      return false;
    });
    return wasRetained - retained;
  };
  window.__mnemaStatus = function () {
    return { tracks: window.__mnemaTracks, bytes: window.__mnemaTotal,
             recording: !!(rec && rec.state === 'recording'),
             stopped: !!window.__mnemaStopped,
             ctxState: ctx && ctx.state, revives: window.__mnemaRevives || 0,
             micMixer: !!micMixerDest, win, startMs: winEpochs[win] || 0,
             unackedBytes: window.__mnemaChunks.reduce(
               (a, c) => a + ((c.loaded && !c.dropped) ? c.len : 0), 0) };
  };

  // Уровень звука созвона на миксе удалённых дорожек: RMS в dBFS
  // (-120..0). Нет пайплайна/анализатора — null (не путать с тишиной).
  // Монитор тикает каждые 100 ms и КОПИТ МАКСИМУМ до чтения. Опрашивает
  // его цикл waitForEnd раз в 10 s: одиночный снимок 43 ms (fft 2048 при
  // 48 кГц) ловит речь с вероятностью едва процентов (job 9: час созвона с
  // речью давно "тишину" 29.9 min — ник одного снимка не попал в фразу).
  // Семантика как у pushSample/readPeak в silence.js (тесты там): тик без
  // доступного измерения не сбрасывает пик, а окно без измерений читатель
  // получает null (таймер тишины не двигается, как раньше).
  let lvlSt = { peak: null, seen: false };
  function sampleLevel() {
    if (!analyser || !ctx || ctx.state !== 'running') return;
    try {
      analyser.getFloatTimeDomainData(anaBuf);
      let sum = 0;
      for (let i = 0; i < anaBuf.length; i++) sum += anaBuf[i] * anaBuf[i];
      const rms = Math.sqrt(sum / anaBuf.length);
      const db = rms <= 0 ? -120 : Math.max(-120, 20 * Math.log10(rms));
      lvlSt = (lvlSt.peak === null || db > lvlSt.peak) ? { peak: db, seen: true } : lvlSt;
    } catch (e) { /* пустое окно как есть */ }
  }
  setInterval(sampleLevel, 100);
  window.__mnemaLevel = function () {
    // син-тик и внутри чтения: в скрытой вкладке Chrome тревожит таймеры
    // (intensive throttling), интервал не идёт — окно пустело бы и тишина
    // набегала бы при живой речи (сценарий job 9). Съёмка по запросу от
    // таймеров не зависит.
    sampleLevel();
    const out = lvlSt.seen ? lvlSt.peak : null;
    lvlSt = { peak: null, seen: false };
    return out;
  };

  // один раз влить wav в канал микрофона (micMixerDest -> Zoom ->
  // участники). В НАШУ запись никуда не льём: запись отрезается до конца
  // приветствия (armEpoch) и приветствие в неё не должно попадать.
  // Повторные вызовы НЕ проигрывают: флаг __mnemaAnnPlayed. Gain-ramp 20 ms
  // чтобы start/stop не давали щелчков амплитудой.
  let annPlaying = false;
  window.__mnemaAnnPlayed = false;
  window.__mnemaPlayAnnouncement = async function (b64) {
    if (window.__mnemaAnnPlayed || annPlaying)
      return { played: false, already: window.__mnemaAnnPlayed, mixer: !!micMixerDest };
    // Без микшера анонс физически некуда играть (участники его не услышат):
    // не открываем пайплайн и НЕ ставим __mnemaAnnPlayed — когда канал
    // появится, анонс ещё можно будет сыграть.
    if (!micMixerDest)
      return { played: false, noMixer: true, already: false };
    ensurePipeline();
    if (ctx.state === 'suspended') { try { await ctx.resume(); } catch (e) { /* */ } }
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const audioBuf = await ctx.decodeAudioData(bytes.buffer);

    annPlaying = true;
    window.__mnemaAnnPlayed = true;
    const gain = ctx.createGain();
    gain.gain.setValueAtTime(0, ctx.currentTime);
    gain.connect(micMixerDest); // в конференцию как 'микрофон'

    const srcNode = ctx.createBufferSource();
    srcNode.buffer = audioBuf;
    srcNode.connect(gain);
    const t0 = ctx.currentTime + 0.05;
    gain.gain.setValueAtTime(0, t0);
    gain.gain.linearRampToValueAtTime(1, t0 + 0.02);
    gain.gain.setValueAtTime(1, t0 + audioBuf.duration);
    gain.gain.linearRampToValueAtTime(0, t0 + audioBuf.duration + 0.02);
    srcNode.start(t0);
    await new Promise((res) => {
      srcNode.onended = res;
      setTimeout(res, (audioBuf.duration + 1) * 1000);
    });
    try { srcNode.disconnect(); gain.disconnect(); } catch (e) { /* */ }
    annPlaying = false;
    return { played: true, viaMic: !!micMixerDest, duration: audioBuf.duration };
  };
})();
`;
