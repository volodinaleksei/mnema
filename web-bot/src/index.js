// Mnema web-bot: запускает записи встреч Zoom через веб-клиент.
// Читает задачи из redis (mnema:launch), шлёт статусы/события обратно в API.
// VNC-сессия (концепт "настройка + экраны встреч") — в vnc_manager.js.
import { createClient } from "redis";
import fs from "node:fs";
import path from "node:path";
import { launchAndRecord, healthCheckSession } from "./recorder.js";
import { salvageFromDisk, salvageFailure } from "./salvage.js";
import { loadConfig, apiHeaders, apiTimeoutMs } from "./config.js";
import { createLogger } from "./log.js";
import { redactText } from "./redact.js";
import { shouldIgnoreVncClose } from "./vnc_guard.js";
import { confirmLaunch, launchGiveUpDetail } from "./launch_retry.js";
import {
  VNC_QUEUE, setVncDeps, handleVncCommand, ensureSetup, startHeartbeat,
  startupCleanup, ensureJobVnc, releaseJobVnc,
} from "./vnc_manager.js";

const log = createLogger("web-bot");
const cfg = loadConfig();

const recorders = new Map();
// stop-команды для job, ещё не взятых в работу (backpressure/в очереди redis):
// запоминаем и применяем в runTask при старте — раньше команда тихо терялась
// (аудит 12.2026). Записи с TTL, чтобы job, который так и не стартовал, не
// копил мусор.
const pendingStops = new Map();
const PENDING_STOP_TTL_MS = 2 * 60 * 60 * 1000;
const salvaging = new Set();
// Аудит: пока salvage задачи собирается (finalize занимает минуты), новый
// запуск той же job не должен трогать её каталог: clearPreviousRaw удалил бы
// сырые сегменты, которые читает salvage, а очистка salvage — файлы нового
// прогона. runTask ждёт завершения salvage (ограниченно — зависший salvage
// не должен вечно блокировать запуск), а повторные salvage той же job
// дедуплицируются множеством salvaging.
const SALVAGE_LAUNCH_WAIT_MS = 10 * 60 * 1000;
const SALVAGE_WAIT_POLL_MS = 1000;

// Salvage под защитой: дедуп по job и регистрация в salvaging (runTask
// ждёт её перед запуском той же job). null, если salvage этой job уже идёт.
async function salvageJob(jobId, onEvent) {
  if (salvaging.has(jobId)) return null;
  salvaging.add(jobId);
  try {
    return await salvageFromDisk(jobId, cfg, onEvent);
  } finally {
    salvaging.delete(jobId);
  }
}

// Один необработанный rejection убивал процесс и все живые записи сразу
// (в современном Node это фатально). Решение: речь в записи продолжается,
// сигнализируем в лог. uncaughtException — то же, но с разрешением выйти,
// если их много (состояние процесса непредсказуемо).
let fatalCount = 0;
process.on("unhandledRejection", (e) => {
  log.error("unhandledRejection:", e && e.stack || e);
});
process.on("uncaughtException", (e) => {
  log.error("uncaughtException:", e && e.stack || e);
  if (++fatalCount >= 5) {
    log.error("too many fatal exceptions — exiting");
    process.exit(1);
  }
});

// Корректно разойтись при `docker stop`: просим рекордеры остановиться,
// даём finalize ограниченное окно (docker grace), иначе finalize дожидается
// только watchdog-ом/salvage после перезапуска.
let draining = false;
function installShutdown() {
  const onSig = async (sig) => {
    if (draining) return;
    draining = true;
    log.info(`${sig}: stopping ${recorders.size} recorders, 25 s to finalize`);
    for (const [id, h] of recorders) {
      try {
        if (h.requestStop) h.requestStop("drain");
        // рекордер ещё не готов (запускается браузер) — сигнал не должен
        // пропасть: recorder проверяет pendingStop перед началом записи
        else h.pendingStop = "drain";
      } catch { /* */ }
    }
    const t0 = Date.now();
    while (recorders.size && Date.now() - t0 < 25000) {
      await sleep(500);
    }
    process.exit(0);
  };
  process.on("SIGTERM", () => onSig("SIGTERM"));
  process.on("SIGINT", () => onSig("SIGINT"));
}

// Файл-молоток на общем volume /data: watchdog api (maintenance_job)
// различает «web-bot умер» (молоток тих) от «web-bot жив, но job без
// событий» — во втором случае salvage не нужен, живой процесс сам
// разберётся (рестарт рекордера/выход по максимуму), и не сбить с паники.
function startHeartbeatFile() {
  const tick = () => {
    try { fs.writeFileSync(cfg.heartbeatFile, String(Date.now())); } catch { /* */ }
  };
  tick();
  setInterval(tick, 15000);
}

// Восстановление задач по сырым сегментам (сироты убитого процесса или
// прерванного finalize). `active`-рекордеры не трогаем.
async function handleSalvage(task) {
  const jobId = task.job_id;
  if (recorders.has(jobId) || salvaging.has(jobId)) return;
  try {
    const ev = (e, d) => { postEvent(jobId, e, d).catch(() => {}); };
    // Инвариант «не удалять сырьё живой записи»: finalize при успехе сносит
    // raw-сегменты, поэтому перед вызовом сверяемся ещё раз — рекордер этой
    // job не появился (salvaging-множество держит и новые запуски: runTask
    // ждёт его перед confirmLaunch).
    if (recorders.has(jobId)) return;
    const res = await salvageJob(jobId, ev);
    if (!res) return; // salvage этой job уже выполняется — не дублируем
    if (res.ok) {
      await postEvent(jobId, "recording_salvaged",
        res.already_finalized ? "запись уже была собрана — досылаю finished"
          : `собрано по сырым сегментам: ${res.duration_s ?? "?"} с`);
      await postFinished(jobId, res);
    } else {
      // no_output и прочие причины раньше молчали: job висел в recording,
      // watchdog повторял salvage каждые ~20 минут без письма и failed.
      const failure = salvageFailure(res);
      if (failure) {
        await postEvent(jobId, "salvage_failed", failure.error);
        await postStatus(jobId, failure.status, failure.fail_reason,
          failure.error);
      }
    }
  } catch (e) {
    log.error(`salvage ${jobId}:`, e);
  }
  // salvaging-запись снимает salvageJob (свой finally) — здесь не трогаем:
  // при res=null-entry принадлежит другому salvage этой же job.
}

// Задача при старте: сырые сегменты без финального raw.webm = сироты
// предыдущего жизненного цикла контейнера. Собираем и досылаем finished.
// Аудит: один долгий salvage раньше блокировал весь скан (а вместе с ним
// чтение launch-очереди) на часы. Каталоги разных job не пересекаются —
// salvage идут параллельно связанным пулом (ffmpeg внутри finalize тяжёлый,
// без разгона на все сироты сразу). Скану также даётся бюджет по времени:
// недописанные salvage продолжают идти в фоне — runTask ждёт их перед
// запуском той же job (см. SALVAGE_LAUNCH_WAIT_MS), поэтому новый рекордер
// и salvage не пишут одновременно в один каталог job.
const STARTUP_SALVAGE_WORKERS = 3;
const STARTUP_SALVAGE_BUDGET_MS = 60 * 1000;

async function startupSalvageScan() {
  const jobsDir = path.join(cfg.dataDir, "jobs");
  let names = [];
  try { names = fs.readdirSync(jobsDir); } catch { return; }
  const orphans = [];
  for (const name of names) {
    if (!/^\d+$/.test(name)) continue;
    const d = path.join(jobsDir, name);
    let files;
    try { files = fs.readdirSync(d); } catch { continue; }
    if (!files.some((f) => /^raw\.\d+_w\d+\.webm$/.test(f))) continue;
    if (files.includes("raw.webm")) continue;
    log.info(`salvage orphans on start: job ${name}`);
    orphans.push(parseInt(name, 10));
  }
  if (!orphans.length) return;
  // фиксированное разбиение по индексу каталога — назначение детерминировано
  const groups = Array.from({ length: STARTUP_SALVAGE_WORKERS }, () => []);
  orphans.forEach((id, i) => groups[i % STARTUP_SALVAGE_WORKERS].push(id));
  let done = false;
  const scan = Promise.allSettled(groups.map((group) => (async () => {
    for (const jobId of group) {
      await handleSalvage({ job_id: jobId, reason: "startup" });
    }
  })())).then(() => { done = true; });
  await Promise.race([scan, sleep(STARTUP_SALVAGE_BUDGET_MS)]);
  if (!done) {
    log.warn(`startup salvage scan: бюджет ${STARTUP_SALVAGE_BUDGET_MS / 1000} с ` +
      "выбран — остаток salvage пойдёт в фоне (runTask дождётся их перед запуском)");
  }
}

// Заряд задач (параллельных Chromium) — без него всплеск расписания
// запускает несколько браузеров сразу, память падает, и пропадает всё.
const MAX_CONCURRENT = intCfg(process.env.BOT_MAX_CONCURRENT, 4);
const inFlight = new Set();

// job_id из очереди используется в путях (rmSync recursive в vnc_manager) —
// пусть какая-нибудь строка = path traversal. Startup-скан проверяет `/^\d+$/`,
// но пути очереди нет. Отказываемся при первой же проверке.
function validJobId(v) {
  return Number.isInteger(v) && v >= 0 && v < 1e9;
}

function parseJob(raw, redis, queueLabel) {
  let obj;
  try { obj = JSON.parse(raw); } catch {
    log.error(`unparseable payload in ${queueLabel} — to DLQ`);
    redis.lPush("mnema:dlq", JSON.stringify({ q: queueLabel, raw: String(raw).slice(0, 2000), ts: new Date().toISOString() })).catch(() => {});
    return null;
  }
  if (!validJobId(obj.job_id)) {
    log.error(`rejected job_id ${JSON.stringify(obj.job_id)} in ${queueLabel} — to DLQ`);
    redis.lPush("mnema:dlq", JSON.stringify({ q: queueLabel, reason: "bad_job_id", raw: String(raw).slice(0, 2000), ts: new Date().toISOString() })).catch(() => {});
    return null;
  }
  return obj;
}

async function main() {
  log.info("start, poll", JSON.stringify({
    prejoin: cfg.prejoinSeconds, joinDeadlineMin: cfg.joinDeadlineMin,
    maxDurationMin: cfg.maxDurationMin, announce: cfg.announceWav,
    announceEnabled: cfg.announceEnabled,
    vncMaxSlots: cfg.vncMaxSlots, maxConcurrent: MAX_CONCURRENT,
  }));
  const redis = createClient({ url: cfg.redisUrl });
  redis.on("error", (e) => log.error("redis:", e.message));
  await redis.connect();
  setVncDeps(redis, cfg);
  installShutdown();
  startHeartbeatFile();
  await startupCleanup();
  // Дожидаемся salvage-скана до чтения launch-очереди (с бюджетом — см.
  // startupSalvageScan): недописанные salvage идут в фоне, а runTask ждёт
  // их перед запуском той же job — новый рекордер и salvage не пишут
  // одновременно в один каталог job.
  try {
    await startupSalvageScan();
  } catch (e) {
    log.error("salvage scan:", e.message);
  }
  try {
    await ensureSetup();
  } catch (e) {
    log.error("failed to bring up setup session:", e.message);
  }
  startHeartbeat();

  const pollState = makePollState();

  while (true) {
    try {
      await pollOnce(redis, pollState);
    } catch (e) {
      log.error("loop error:", e.message);
      await sleep(3000);
    }
  }
}

// Один оборот чтения очередей (аудит 12.2026: вынесен из main, чтобы
// dispatch-логика — backpressure, dedupe, stop/salvage/vnc/healthcheck —
// была исполняемо протестирована, а не только статически).
// Состояние оборота (processing/hcBusy) держится в замыкании makePollState.
function makePollState() {
  const state = { processing: new Set(), hcBusy: false };
  return state;
}

async function pollOnce(redis, state) {
  const { processing } = state;
  // 1. новые задачи старта
  const item = await redis.brPop("mnema:launch", 2);
  if (item) {
    const task = parseJob(item.element, redis, "mnema:launch");
    if (task && !processing.has(task.job_id)) {
      if (inFlight.size >= MAX_CONCURRENT) {
        // не теряем задачу: возврат в очередь (LPUSH = в голову), отдадим
        // попозже когда освободится slot; отрыв не будет, но и OOM нет
        await redis.lPush("mnema:launch", item.element);
        log.warn("recording backlog (cap", MAX_CONCURRENT, ") — back to queue");
        await sleep(3000);
      } else {
        processing.add(task.job_id);
        inFlight.add(task.job_id);
        runTask(task, redis).finally(() => {
          processing.delete(task.job_id);
          inFlight.delete(task.job_id);
        });
      }
    }
  }
  const stop = await redis.rPop("mnema:stop");
  if (stop) {
    const s = parseJob(stop, redis, "mnema:stop");
    if (s) {
      log.info("stop requested for", s.job_id, s.reason || "");
      const h = recorders.get(s.job_id);
      if (h?.requestStop) h.requestStop(s.reason);
      else if (h) h.pendingStop = s.reason; // ещё не готов (recorder запускается)
      else {
        // job ещё не взят в работу (backpressure/redis) — запоминаем stop,
        // runTask применит его при старте; молча терять нельзя
        pendingStops.set(s.job_id, { reason: s.reason || "", ts: Date.now() });
        log.warn(`stop for not-yet-started job ${s.job_id} — deferred` +
                 ` (${s.reason || "stop"})`);
      }
    }
  }
  gcPendingStops();
  const salv = await redis.rPop("mnema:salvage");
  if (salv) {
    const s = parseJob(salv, redis, "mnema:salvage");
    if (s) {
      log.info("salvage requested for", s.job_id, s.reason || "");
      handleSalvage(s).catch((e) => log.error("salvage:", e.message));
    }
  }
  const vncCmd = await redis.rPop(VNC_QUEUE);
  if (vncCmd) {
    let obj = null;
    try { obj = JSON.parse(vncCmd); } catch {
      log.error("vnc command: unparseable JSON");
    }
    if (obj) {
      // vnc-команды ключаются не только по job_id (есть setup-команды)
      if (obj.job_id !== undefined && obj.job_id !== null && !validJobId(obj.job_id)) {
        log.error("vnc command: rejected job_id", obj.job_id);
      } else if (shouldIgnoreVncClose(obj.action, obj.job_id,
                                      recorders.has(obj.job_id))) {
        log.warn(`vnc close ${obj.job_id}: запись активна — команда проигнорирована`);
      } else {
        handleVncCommand(obj).catch((e) => log.error("vnc command:", e.message));
      }
    }
  }
  const hc = await redis.rPop("mnema:session_healthcheck");
  if (hc && state.hcBusy) {
    // Аудит: pop-нутая команда не должна молча пропадать — healthcheck
    // занят живым Chromium: возвращаем в голову очереди, следующий тик
    // подхватит, когда hcBusy снимется.
    await redis.lPush("mnema:session_healthcheck", hc);
  } else if (hc) {
    // health-check запускает живой Chromium (до ~45 с) — будучи здесь,
    // он блокировал всю очередь (launch/stop stalling). Отделяем.
    state.hcBusy = true;
    healthCheckSession(cfg).then(async (ok) => {
      await redis.lPush("mnema:session_health",
        JSON.stringify({ ok, ts: new Date().toISOString() }));
    }).catch((e) => log.error("healthcheck:", e.message))
      .finally(() => { state.hcBusy = false; });
  }
}

function intCfg(v, d) {
  const n = parseInt(v, 10);
  return Number.isFinite(n) && n > 0 ? n : d;
}

function gcPendingStops() {
  const now = Date.now();
  for (const [id, e] of pendingStops) {
    if (now - e.ts > PENDING_STOP_TTL_MS) pendingStops.delete(id);
  }
}

async function runTask(task, redis) {
  const { job_id } = task;
  const recordersHolder = { requestStop: null };
  // отложенный stop (job ещё не была в работе, когда команда пришла):
  // применяем до confirmLaunch — он проверит isCancelled до POST launching
  // и не отправит подтверждение/не запустит браузер
  const deferredStop = pendingStops.get(job_id);
  pendingStops.delete(job_id);
  if (deferredStop) {
    recordersHolder.pendingStop = deferredStop.reason || "stop";
    log.warn(`job ${job_id}: deferred stop applied before start` +
             ` (${recordersHolder.pendingStop})`);
  }
  recorders.set(job_id, recordersHolder);
  try {
    // Аудит: runtime-salvage этой job может ещё собираться (finalize занимает
    // минуты): запуск сейчас — clearPreviousRaw удалил бы сырые сегменты,
    // которые читает salvage, а очистка salvage — файлы нового прогона.
    // Ждём завершения salvage (ограниченно: зависший salvage не должен
    // вечно блокировать запуск; по истечении окна job закрываем failed —
    // это видимее, чем уничтожить сырьё).
    const salvageWaitUntil = Date.now() + SALVAGE_LAUNCH_WAIT_MS;
    while (salvaging.has(job_id) && !draining && !recordersHolder.pendingStop) {
      if (Date.now() >= salvageWaitUntil) {
        log.error(`job ${job_id}: salvage всё ещё идёт через ` +
          `${Math.round(SALVAGE_LAUNCH_WAIT_MS / 60000)} мин ожидания — запуск пропущен`);
        await postEvent(job_id, "launch_deferred",
          "salvage предыдущей записи ещё собирается — запуск пропущен");
        await postStatus(job_id, "failed", "salvage_in_progress",
          "salvage предыдущей записи ещё выполняется; запуск пропущен, " +
          "чтобы не уничтожить сырые сегменты").catch(() => {});
        return;
      }
      await sleep(SALVAGE_WAIT_POLL_MS);
    }
    // P2-7: одной попытки мало. apiPost исчерпал 5 сетевых retry — значит
    // API был недоступен минуты, но встреча ещё идёт. Подтверждаем launching
    // с backoff (повтор идемпотентен: «уже launching» API отдаёт как ok),
    // пока не выйдет окно. Отмена/дрейн прерывают ожидание.
    const launch = await confirmLaunch({
      jobId: job_id,
      postStatus,
      isCancelled: () => draining || Boolean(recordersHolder.pendingStop),
      onRetry: ({ attempt, delayMs, status, text }) => {
        const err = status ? `HTTP ${status}` : "нет ответа";
        const waitS = Math.max(1, Math.round(delayMs / 1000));
        log.warn(`job ${job_id}: launching not confirmed (${err}` +
                 `${text ? `: ${text}` : ""}), retry ${attempt + 1} in ${waitS} s`);
        // журнал встречи: оператор видит, что запуск не молчал, а бился
        postEvent(job_id, "launch_retry",
          `статус launching не подтверждён (${err}` +
          `${text ? `: ${text}` : ""}); повтор через ${waitS} с`)
          .catch(() => {});
      },
    });
    if (!launch.ok) {
      if (launch.cancelled) {
        const reason = recordersHolder.pendingStop || (draining ? "drain" : "stop");
        log.info(`job ${job_id}: launch retry stopped (${reason})`);
        // запись не начиналась: закрываем launching, иначе job висит до
        // watchdog-а. launch_timeout — уже решение watchdog-а (он сам
        // переведёт в failed), drain — процесс завершается.
        if (reason !== "drain" && reason !== "launch_timeout") {
          await postStatus(job_id, "cancelled", "manual_leave",
            `остановлено до начала записи (${reason})`).catch(() => {});
        }
        return;
      }
      if (launch.terminal) {
        // Статус мог быть отменён между push-ем и стартом (API: 409) или
        // задача удалена. Без "launching" записывать нельзя: отменённая
        // встреча иначе войдёт в Zoom и потеряет запись (finished будет
        // already). Повтор не поможет — это осознанный ответ API.
        log.warn(`job ${job_id}: launching rejected (${launch.status}) — skip`);
        return;
      }
      // Окно повторов вышло: не пропадаем молча — событие в журнал и
      // failed(launch_failed), по нему api отправит письмо оператору.
      const detail = launchGiveUpDetail(launch);
      log.error(`job ${job_id}: ${detail} — встречу запустить не удалось`);
      await postEvent(job_id, "launch_failed", detail);
      await postStatus(job_id, "failed", "launch_failed", detail);
      return;
    }
    const onEvent = (ev, detail) => {
      postEvent(job_id, ev, detail).catch(() => {});
      if (ev === "joined") postStatus(job_id, "recording").catch(() => {});
    };
    const vnc = await ensureJobVnc(job_id);
    let run;
    try {
      run = await launchAndRecord(job_id, cfg, recordersHolder, onEvent, vnc);
    } finally {
      await releaseJobVnc(job_id);
    }
    if (run.ok) {
      // Страховка: onEvent("joined") шлёт recording без await. Если статус
      // не дошёл, /finished из launching раньше молча проглатывался, и
      // watchdog через 30 мин останавливал запись. Подтверждаем статус перед
      // финализацией (повтор идемпотентен: API ответит already).
      await postStatus(job_id, "recording");
      await postFinished(job_id, run);
    } else if (run.fail_reason === "cancelled") {
      await postStatus(job_id, "cancelled", "manual_leave", run.error).catch(() => {});
    } else {
      await postStatus(job_id, "failed", run.fail_reason, run.error, null,
                       run.screenshot_path || null);
    }
  } catch (e) {
    log.error(`job ${job_id} task error:`, e);
    const reason = classifyFatal(e);
    // возможно запись уже шла и чанки на диске — пытаемся спасти то,
    // что есть, прежде чем сообщать о пробеле
    try {
      // через salvageJob: регистрация в salvaging — новый запуск этой job
      // дождётся сборки (гард в начале runTask)
      const res = await salvageJob(job_id, (ev2, d2) =>
        postEvent(job_id, ev2, d2).catch(() => {}));
      if (res && res.ok) {
        await postEvent(job_id, "recording_salvaged",
          `задача упала (${reason}) — запись собрана из сохранённого`);
        await postFinished(job_id, res);
        return;
      }
    } catch { /* нет сырых — сообщаем failed как бывало */ }
    await postStatus(job_id, "failed", reason, String(e.message || e)).catch(() => {});
  } finally {
    recorders.delete(job_id);
  }
}

function classifyFatal(e) {
  const t = String(e.message || e).toLowerCase();
  if (t.includes("rtms") || t.includes("automated bot")) return "zoom_requires_rtms";
  if (t.includes("sign in") || t.includes("login")) return "auth_session_missing";
  return "page_crash";
}

// --- API klients -------------------------------------------------------------
// Retry с backoff: один незаписанный finished = потерянная встреча на уровне
// оркестрации (job висит в recording до вечности), хотя данные на диске.
// 4xx (409 невалидный переход, 404 нет задачи) — не retry: ситуация не
// исправится повтором.
const API = process.env.API_URL || "http://api:8000";
const API_RETRIES = 5;
const API_TIMEOUT = apiTimeoutMs();

async function apiPost(url, body) {
  let lastErr = "";
  for (let i = 0; i < API_RETRIES; i++) {
    try {
      const r = await fetch(url, {
        method: "POST", headers: apiHeaders(),
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(API_TIMEOUT),
      });
      if (r.ok) return { ok: true, status: r.status };
      const text = await r.text().catch(() => "");
      if (r.status >= 400 && r.status < 500) return { ok: false, status: r.status, text };
      lastErr = `${r.status}: ${text}`;
    } catch (e) {
      lastErr = String(e.message || e);
    }
    await sleep(Math.min(30000, 1000 * 2 ** i) + Math.random() * 500);
  }
  return { ok: false, status: 0, text: lastErr };
}

async function postEvent(jobId, event, detail) {
  const r = await apiPost(`${API}/api/jobs/${jobId}/events`,
    { event, detail: redactText(detail || "") });
  if (!r.ok) log.error(`event post ${jobId} -> ${r.status} ${r.text || ""}`);
}

async function postStatus(jobId, status, failReason, error, attempts, screenshotPath) {
  const r = await apiPost(`${API}/api/jobs/${jobId}/status`,
    { status, fail_reason: failReason || null,
      error: error ? redactText(error) : null,
      attempts: attempts ?? null, screenshot_path: screenshotPath || null });
  if (!r.ok) log.error(`status post ${jobId} -> ${r.status} ${r.text || ""}`);
  return r;
}

async function postFinished(jobId, run) {
  const r = await apiPost(`${API}/api/jobs/${jobId}/finished`, {
    webm_path: run.webm, wav_path: run.wav || null, mp3_path: run.mp3 || null,
    duration_s: run.duration_s || null,
    sizes: run.sizes || {},
    end_reason: run.end_reason || null,
  });
  if (!r.ok) {
    log.error(`finished post ${jobId} -> ${r.status} ${r.text || ""} — ` +
              `recording on disk, watchdog will retry`);
    // сигнализируем о невозможности сообщить о завершении — это именно тот
    // случай, когда молоток+watchdog единственный путь к данным
    apiPost(`${API}/api/alert`, {
      subject: `Finished не дошёл: job ${jobId}`,
      body: `web-bot не смог сообщить о завершении записи задачи ${jobId} (${r.status} ${r.text || ""}). Файлы на диске; watchdog справится, но проверьте.`,
      dedup_key: `finished_fail_${jobId}`,
    }).catch(() => {});
  }
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

main().catch((e) => { log.error(e); process.exit(1); });
