// Менеджер VNC-сессий (новый концепт):
//
//   * setup-сессия (slot 0 = постоянный экран :99 / noVNC :6080 / host 8080):
//     живой Chrome на базовом профиле cfg.zoomProfileDir с открытым Zoom.
//     Оператор входит в аккаунт через noVNC — печеньки и отпечатки остаются
//     в базовом профиле. Крах браузера — авто-перезапуск (до 5 в час).
//
//   * сессии встреч (слоты 1..cfg.vncMaxSlots): при старте задачи менеджер
//     поднимает свой дисплей :99+slot (Xvfb + x11vnc :5900+slot + websockify
//     :6080+slot) и делает свежую копию базового профиля в
//     <dataDir>/zoom-profiles/job-<id>. Browser запускает recorder
//     (launchPersistentContext, DISPLAY=sess.display) — при reCAPTCHA оператор
//     открывает http://<host>:<portBase+slot>/vnc.html и проходит её в этом
//     окне. По завершении задачи slot освобождается, копия профиля сгорает.
//
//   * Состояние всех сессий — redis-hash `mnema:vnc_sessions`
//     (поля "setup" | "job-<id>", JSON); api читает его и строит ссылки UI.
//   * Команды — redis-list `mnema:vnc`:
//     {action: setup_open | setup_restart | open | close, job_id?}.
//
//   * Все изменения состояния (поднятие/Release слотов) идут через
//     передаточный замок withLock: в нём же так может быть только одна
//     операция allocation — это исключает TOCTOU двух `open` команд.
import { chromium } from "playwright";
import { spawn, execFile, execFileSync } from "node:child_process";
import { promisify } from "node:util";
import net from "node:net";
import fs from "node:fs";
import path from "node:path";
import { createLogger } from "./log.js";
import { vncExposureWarning } from "./config.js";
import { chromiumEnv } from "./chromium_env.js";
import {
  shouldRemoveProfile, sweepFailureScreenshots, startFailureScreenshotCleanup,
  failureScreenshotsDir, SCREENSHOT_MAX_AGE_MS,
} from "./artifact_gc.js";
import { jobMaxLifeMs, x11vncArgsFor } from "./vnc_guard.js";
import { storeVncPassword } from "./vnc_passwd.js";


export const VNC_QUEUE = "mnema:vnc";
const log = createLogger("vnc");
const VNC_HASH = "mnema:vnc_sessions";
const SETUP_KEY = "setup";
const execFileP = promisify(execFile);

const NOVNC_WEB = process.env.NOVNC_DIR || "/usr/share/novnc";
const ZOOM_HOME = "https://app.zoom.us/wc/home";

let _cfg = null;
let _redis = null;
const sessions = new Map(); // "setup" | "job-<id>" -> sess
let heartbeatTimer = null;
let vncPasswordFile = null;

export function setVncDeps(redis, cfg) {
  _redis = redis; _cfg = cfg;
  const w = vncExposureWarning(cfg);
  if (w) log.warn(w);
}
export function profilesRoot() {
  const dataDir = _cfg?.dataDir || process.env.DATA_DIR || "/data";
  return path.join(dataDir, "zoom-profiles");
}
// Внешний порт noVNC для слота (docker public = vncPublicPortBase + slot).
export function publicVncPort(cfg, slot) {
  return (cfg?.vncPublicPortBase ?? _cfg?.vncPublicPortBase ?? 8080) + (slot ?? 0);
}
const keyFor = (jobId) => `job-${jobId}`;

// ------------------------------------------------------------------ передаточный замок
let lockChain = Promise.resolve();
function withLock(fn) {
  const run = lockChain.then(fn, fn);
  lockChain = run.then(() => undefined, () => undefined);
  return run;
}

// -------------------------------------------------------------------- утилиты
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
function nowIso() { return new Date().toISOString(); }

function portListening(port, host = "127.0.0.1") {
  return new Promise((resolve) => {
    const s = net.connect({ port, host });
    const done = (v) => { s.destroy(); resolve(v); };
    s.setTimeout(1000);
    s.on("connect", () => done(true));
    s.on("error", () => done(false));
    s.on("timeout", () => done(false));
  });
}

async function waitPortOpen(port, timeoutMs) {
  const until = Date.now() + timeoutMs;
  while (Date.now() < until) {
    if (await portListening(port)) return true;
    await sleep(400);
  }
  return false;
}

async function waitXSocket(displayNum, timeoutMs) {
  const sock = `/tmp/.X11-unix/X${displayNum}`;
  const until = Date.now() + timeoutMs;
  while (Date.now() < until) {
    if (fs.existsSync(sock)) return true;
    await sleep(300);
  }
  return false;
}

function spawnDaemon(args0, rest, opts = {}) {
  const p = spawn(args0, rest, { detached: true, stdio: "ignore", ...opts });
  p.on("error", (e) => log.error(`spawn ${args0}:`, e.message));
  return p.pid;
}

function killTree(pid) {
  if (!pid) return;
  try { process.kill(-pid, "SIGTERM"); return; } catch { /* не группа — пробуем pid */ }
  try { process.kill(pid, "SIGTERM"); } catch { /* уже нет */ }
}

function pkill(pattern) {
  try { execFileSync("pkill", ["-f", pattern], { stdio: "ignore" }); }
  catch { /* процессов нет — норм */ }
}

function pgrepCount(pattern) {
  try {
    const out = execFileSync("pgrep", ["-f", pattern],
      { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] });
    return out.split("\n").filter(Boolean).length;
  } catch { return 0; }
}

// pkill/pgrep -f матчится подстрокой по всей командной строке: без якоря
// "user-data-dir=/data/zoom-profile" убивал бы браузеры всех встреч
// (/data/zoom-profiles/job-N), а "job-1" — встречи "job-12". Якорь ( |$) —
// за значением флага всегда следующий аргумент (пробел) или конец строки.
const profileProcPattern = (profileDir) => `user-data-dir=${profileDir}( |$)`;

export function cleanSingletonLocks(profileDir) {
  for (const f of ["SingletonLock", "SingletonCookie", "SingletonSocket"]) {
    try { fs.rmSync(path.join(profileDir, f), { force: true }); } catch { /* нет — норм */ }
  }
}

// Всегда с нуля: печеньки/отпечатки базового профиля, но без ключей
// (Login Data), кэшей и остаточных блокировок — индивидуальная «личность»
// встречи не пересечётся с setup-браузером.
// Аудит: cp был синхронным (execFileSync) и блокировал event-loop на всё
// время копирования профиля (сотни МБ) — redis-опрос очереди и flush-таймеры
// живых записей останавливались. Теперь async (как webm_fix.js); вызывающий
// код awaits-ом сохраняет прежний порядок (копия завершена до запуска браузера).
export async function freshProfileCopy(srcDir, dstDir) {
  fs.rmSync(dstDir, { recursive: true, force: true });
  fs.mkdirSync(dstDir, { recursive: true });
  if (srcDir !== dstDir && fs.existsSync(srcDir)) {
    await execFileP("cp", ["-a", `${srcDir}/.`, dstDir]);
    fs.rmSync(path.join(dstDir, "Default", "Login Data"), { force: true });
    fs.rmSync(path.join(dstDir, "Default", "Login Data-journal"), { force: true });
    for (const junk of ["Default/Cache", "Default/Code Cache", "Default/GPUCache",
                        "GrShaderCache", "ShaderCache"]) {
      fs.rmSync(path.join(dstDir, junk), { recursive: true, force: true });
    }
  }
  cleanSingletonLocks(dstDir);
}

// --------------------------------------------------------- redis-hash состояния
async function readHash() {
  if (!_redis || !_redis.isReady) return {};
  try { return await _redis.hGetAll(VNC_HASH); }
  catch (e) { log.error("hGetAll:", e.message); return {}; }
}

function parseEntry(raw) { try { return JSON.parse(raw); } catch { return null; } }

async function publish(sess, status, error = null) {
  sess.status = status;
  if (!_redis || !_redis.isReady) return;
  try {
    // public_port — источник истины для JS: api доверяет ему (режим
    // VNC_PUBLIC_PORT_BASE в другом контейнере уже не разъедется молча)
    await _redis.hSet(VNC_HASH, sess.key, JSON.stringify({
      kind: sess.kind, job_id: sess.jobId ?? null, slot: sess.slot,
      display: sess.display, ws_port: sess.wsPort, profile: sess.profileDir,
      public_port: publicVncPort(_cfg, sess.slot),
      status, error, ts: nowIso(), started_ts: sess.startedTs || null,
    }));
  } catch (e) { log.error("publish:", e.message); }
}

async function dropHashKey(key) {
  try { if (_redis && _redis.isReady) await _redis.hDel(VNC_HASH, key); } catch { /* */ }
}

// ------------------------------------------------------------- дисплейный стек
function x11vncArgs(sess) {
  // fail-closed логика в x11vncArgsFor (vnc_guard.js, экспорт для тестов):
  // пароль задан, а rfbauth-файл не записан — бросаем, а не стартуем с -nopw
  return x11vncArgsFor(sess, _cfg.vncPassword, vncPasswordFile);
}

function websockifyArgs(sess) {
  const bind = _cfg.vncBindAddr ? `${_cfg.vncBindAddr}:` : "";
  const args = [`${bind}${sess.wsPort}`, `localhost:${sess.rfbPort}`,
    "--web", NOVNC_WEB];
  return args;
}

async function ensureDisplayStack(sess) {
  // Аудит 12.2026: Xvfb/x11vnc/websockify получали полный process.env
  // (API_TOKEN, INTERNAL_API_TOKEN, VNC_PASSWORD, REDIS_URL в
  // /proc/<pid>/environ). Демонам довольно allowlist без секретов — DISPLAY
  // им не нужен (x11vnc берёт дисплей из -display, вебsockify — из argv).
  const denv = chromiumEnv({});
  if (!(await portListening(sess.rfbPort))) {
    try { fs.rmSync(`/tmp/.X${sess.displayNum}-lock`, { force: true }); } catch { /* */ }
    try { fs.rmSync(`/tmp/.X11-unix/X${sess.displayNum}`, { force: true }); } catch { /* */ }
    sess.xvfbPid = spawnDaemon("Xvfb",
      [`:${sess.displayNum}`, "-screen", "0", _cfg.vncScreen], { env: denv });
    if (!(await waitXSocket(sess.displayNum, 15000))) {
      throw new Error(`Xvfb :${sess.displayNum} не поднимается`);
    }
    const args = x11vncArgs(sess);
    sess.x11vncPid = spawnDaemon("x11vnc", args, { env: denv });
    if (!(await waitPortOpen(sess.rfbPort, 15000))) throw new Error("x11vnc не поднимается");
  }
  if (!(await portListening(sess.wsPort))) {
    sess.wsPid = spawnDaemon("websockify", websockifyArgs(sess), { env: denv });
    if (!(await waitPortOpen(sess.wsPort, 10000))) throw new Error("websockify не поднимается");
  }
}

function teardownStack(sess) {
  killTree(sess.xvfbPid); killTree(sess.x11vncPid); killTree(sess.wsPid);
  // старые процессы от предыдущего жизненного цикла (pid-ов нет) — по cmdline
  pkill(`Xvfb :${sess.displayNum}( |$)`);
  pkill(`x11vnc -display :${sess.displayNum}( |$)`);
  // занятые варианты: `websockify 6081 ...` и `websockify 0.0.0.0:6081 ...`
  pkill(`websockify (${sess.wsPort}|[^ ]*:${sess.wsPort})( |$)`);
}

// -------------------------------------------------------------- структура сессии
function makeSess(key, kind, jobId, slot) {
  return {
    key, kind, jobId: jobId ?? null, slot, status: "allocating",
    displayNum: 99 + slot, display: `:${99 + slot}`,
    rfbPort: 5900 + slot, wsPort: 6080 + slot,
    profileDir: kind === SETUP_KEY ? _cfg.zoomProfileDir
      : path.join(profilesRoot(), `job-${jobId}`),
    browserPid: null, xvfbPid: null, x11vncPid: null, wsPid: null,
    startedTs: null, restarts: 0, lastRestartTs: 0,
  };
}

function browserAlive(profileDir) {
  return pgrepCount(profileProcPattern(profileDir)) > 0;
}

function launchSetupBrowser(sess) {
  cleanSingletonLocks(sess.profileDir);
  const pid = spawnDaemon(chromium.executablePath(), [
    `--user-data-dir=${sess.profileDir}`,
    "--no-first-run", "--no-default-browser-check", "--no-sandbox",
    "--disable-dev-shm-usage", "--start-maximized",
    "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
    "--autoplay-policy=no-user-gesture-required",
    ZOOM_HOME,
  // P2-13: Chromium setup-сессии получает минимальное env + DISPLAY, без
  // секретов web-bot (API_TOKEN, INTERNAL_API_TOKEN, REDIS_URL, SMTP_*, ...).
  ], { env: chromiumEnv({ display: sess.display }) });
  if (!pid) throw new Error("не удалось запустить Chrome setup-сессии");
  sess.browserPid = pid;
}

// ------------------------------------------------------------------ setup
async function ensureSetupInner() {
  const cur = sessions.get(SETUP_KEY);
  if (cur && browserAlive(cur.profileDir)) return cur;
  await stopSessionInner(SETUP_KEY);
  const sess = makeSess(SETUP_KEY, SETUP_KEY, null, 0);
  sessions.set(SETUP_KEY, sess); // резервация до первого Await
  try {
    await ensureDisplayStack(sess);
    await publish(sess, "starting");
    launchSetupBrowser(sess);
  } catch (e) {
    sessions.delete(SETUP_KEY);
    teardownStack(sess);
    await publish(sess, "failed", e.message);
    throw e;
  }
  sess.startedTs = nowIso();
  await publish(sess, "running");
  log.info(`setup: ${sess.display}, profile ${sess.profileDir}`);
  return sess;
}

export function ensureSetup() { return withLock(ensureSetupInner); }

// Убиваем только браузер setup-экрана (дисплей стоит на месте), затем
// поднимаем живой вновь. Смахиваем "browser умер" со сменной ссылки UI.
export async function restartSetup() {
  return withLock(async () => {
    const cur = sessions.get(SETUP_KEY);
    if (cur) pkill(profileProcPattern(cur.profileDir));
    return ensureSetupInner();
  });
}

// ---------------------------------------------------------------- job-сессии
async function pickFreeSlot() {
  const used = new Set();
  const hash = await readHash();
  for (const [k, raw] of Object.entries(hash)) {
    if (!k.startsWith("job-")) continue;
    const v = parseEntry(raw);
    if (v && Number.isInteger(v.slot)) {
      // жив ли профиль — если нет, след старой жизни, slot свободен
      if (v.profile && browserAlive(v.profile)) used.add(v.slot);
    }
  }
  for (const s of sessions.values()) if (s.kind === "job") used.add(s.slot);
  for (let s = 1; s <= _cfg.vncMaxSlots; s++) if (!used.has(s)) return s;
  return null;
}

async function ensureJobVncInner(jobId) {
  const key = keyFor(jobId);
  const live = sessions.get(key);
  if (live && live.status !== "failed") return live;
  if (live) { // перезапуск неудавшейся сессии: убиваем след и slot
    sessions.delete(key);
    await dropHashKey(key);
  }
  const slot = await pickFreeSlot();
  if (slot == null) {
    log.error(`no free slots for job ${jobId} (max ${_cfg.vncMaxSlots})`);
    return null;
  }
  const sess = makeSess(key, "job", jobId, slot);
  sessions.set(key, sess); // резервация синхронно перед long-Await
  try {
    await ensureDisplayStack(sess);
    fs.mkdirSync(profilesRoot(), { recursive: true });
    await freshProfileCopy(_cfg.zoomProfileDir, sess.profileDir);
    sess.startedTs = nowIso();
    await publish(sess, "ready");
    log.info(`job ${jobId}: slot ${slot}, ${sess.display}, profile ${sess.profileDir}`);
    return sess;
  } catch (e) {
    log.error(`ensureJobVnc(${jobId}):`, e.message);
    sessions.delete(key);
    teardownStack(sess);
    await dropHashKey(key);
    return null;
  }
}

// Возврат: sess {display, profileDir, wsPort, slot} | null (нет слотов /
// отказ стека). Browser НЕ запускает — его запускает recorder.
export function ensureJobVnc(jobId) { return withLock(() => ensureJobVncInner(jobId)); }

// Полное освобождение: страховой pkill браузера (якорный), стек дисплея,
// копия профиля.
async function releaseJobVncInner(jobId) {
  const key = keyFor(jobId);
  await stopSessionInner(key);
  await dropHashKey(key);
  try {
    fs.rmSync(path.join(profilesRoot(), `job-${jobId}`),
      { recursive: true, force: true });
  } catch { /* нет */ }
}

export function releaseJobVnc(jobId) {
  return withLock(() => releaseJobVncInner(jobId));
}

async function stopSessionInner(key) {
  const sess = sessions.get(key);
  sessions.delete(key);
  if (!sess) return;
  pkill(profileProcPattern(sess.profileDir));
  killTree(sess.browserPid);
  if (sess.kind === "job") teardownStack(sess);
}

// -------------------------------------------------------------- команды очереди
export async function handleVncCommand(msg) {
  const { action, job_id: jobId } = msg || {};
  if (action === "setup_open") { await ensureSetup(); return; }
  if (action === "setup_restart") { await restartSetup(); return; }
  if (jobId == null) return;
  if (action === "open") { await ensureJobVnc(jobId); return; }
  if (action === "close") { await releaseJobVnc(jobId); return; }
  log.warn("unknown action:", action);
}

// --------------------------------------------------------------- живость
export function startHeartbeat() {
  if (heartbeatTimer) return;
  heartbeatTimer = setInterval(() => {
    if (heartbeatBusy) return;
    heartbeatBusy = true;
    heartbeatTick().catch((e) => log.error("heartbeat:", e.message))
      .finally(() => { heartbeatBusy = false; });
  }, 15000);
}
let heartbeatBusy = false;

// Живость сессии + GC: slot освобождается, когда браузер встречи умер
// (recorder завершил / упал) спустя минуты; экраны, созданные через API, но
// так и не использованные (никто не запускал browser), живут 15 min; жёсткий
// cap — 6 часов. Ещё — ревизии re-publish: если записи в redis-hash
// пропали (сбой redis, FLUSHALL), но сессии живы — вновь публикуем, иначе
// панель вечно показывает «не создана».
const JOB_DEAD_GRACE_MS = 60000;
const JOB_READY_TTL_MS = 15 * 60000;

// Если записи в redis пропали (сбой/FLUSHALL), но сессии живы — публикуем
// заново, иначе панель вечно показывает «не создана».
async function republishMissing() {
  if (!_redis || !_redis.isReady) return;
  const hash = await readHash();
  for (const [key, sess] of sessions) {
    if (hash[key]) continue;
    await publish(sess, sess.status || "starting");
  }
}

async function heartbeatTickInner() {
  await republishMissing();
  const setup = sessions.get(SETUP_KEY);
  if (!setup) {
    // если при старте setup не поднялся (нет redis / Xvfb) — пробуем снова
    try { await ensureSetupInner(); } catch { /* перезапросим в следующем тике */ }
  } else if (!browserAlive(setup.profileDir)) {
    if (Date.now() - setup.lastRestartTs > 3600000) setup.restarts = 0;
    if (setup.restarts < 5) {
      setup.restarts += 1;
      setup.lastRestartTs = Date.now();
      log.warn(`setup browser died; restart #${setup.restarts}`);
      try {
        launchSetupBrowser(setup);
        await publish(setup, "running");
      } catch (e) {
        await publish(setup, "failed", e.message);
      }
    } else {
      await publish(setup, "failed", "setup-браузер умирает повторно >5 раз в час");
    }
  }
  for (const [key, sess] of [...sessions]) {
    if (key === SETUP_KEY) continue;
    if (browserAlive(sess.profileDir)) {
      sess.everAlive = true;
      sess.deadSince = 0;
      if (sess.status !== "running") await publish(sess, "running");
      continue;
    }
    sess.deadSince = sess.deadSince || Date.now();
    const bornTs = sess.startedTs ? Date.parse(sess.startedTs) : 0;
    const readyUnused = !sess.everAlive && (Date.now() - bornTs > JOB_READY_TTL_MS);
    const stale = readyUnused ||
      (sess.everAlive && Date.now() - sess.deadSince > JOB_DEAD_GRACE_MS) ||
      (bornTs && Date.now() - bornTs > jobMaxLifeMs(_cfg));
    if (stale) {
      log.info(`job ${sess.jobId}: slot ${sess.slot} released`);
      await releaseJobVncInner(sess.jobId);
    }
  }
}

export function heartbeatTick() { return withLock(heartbeatTickInner); }

export function screenshotsRoot() {
  const dataDir = _cfg?.dataDir || process.env.DATA_DIR || "/data";
  return failureScreenshotsDir(dataDir);
}

// Старт контейнера: следы от предыдущего жизненного цикла не значимы —
// job-записи убиваем. Ещё — предупреждение о несовместимой
// публикации портов (compose публикует 8080-8100:6080-6100 по умолчанию).
function cleanupStaleArtifacts() {
  const now = Date.now();
  const profileMaxAgeMs = 24 * 3600 * 1000;
  let removed = 0;
  try {
    for (const name of fs.readdirSync(profilesRoot())) {
      const p = path.join(profilesRoot(), name);
      let st;
      try { st = fs.statSync(p); } catch { continue; }
      if (!st.isDirectory()) continue;
      if (!shouldRemoveProfile(name, st.mtimeMs, now, profileMaxAgeMs)) continue;
      try { fs.rmSync(p, { recursive: true, force: true }); removed += 1; }
      catch { /* профиль занят/нет прав — не критично */ }
    }
  } catch { /* каталога ещё нет */ }
  if (removed) log.info(`startup GC: removed ${removed} stale artifacts`);
  // Скриншоты чистит та же функция, что и суточный таймер (см. ниже).
  sweepFailureScreenshots(screenshotsRoot(), { nowMs: now, maxAgeMs: SCREENSHOT_MAX_AGE_MS, log });
}

// Долгоживущий процесс не перезапускается, поэтому кроме стартовой уборки
// нужна периодическая: иначе скриншоты сбоев копятся бесконечно.
let screenshotCleanup = null;
function startScreenshotCleanup() {
  if (screenshotCleanup) return;
  screenshotCleanup = startFailureScreenshotCleanup(screenshotsRoot(), { log });
}


export async function startupCleanup() {
  if (_cfg.vncPublicPortBase !== 8080 || _cfg.vncMaxSlots > 20) {
    log.warn("VNC_PUBLIC_PORT_BASE/VNC_MAX_SLOTS differ from default — " +
      "the port range published in docker-compose (8080-8100:6080-6100, env " +
      "VNC_PUBLISHED_RANGE) must match them, otherwise links point to " +
      "unpublished ports");
  }
  if (_cfg.vncPassword) {
    // x11vnc прошивает пароль в шифрованном виде из файла; не пишем в ps/cmdline
    vncPasswordFile = "/tmp/mnema-vnc.passwd";
    // P3-4: пароль уходит в stdin x11vnc, а не в argv (ps у соседей по
    // контейнеру его не увидит); файл пишется с режимом 0600.
    // Аудит 12.2026 (fail-closed): без try/catch — сбой записи rfbauth
    // раньше молча ронял все сессии на -nopw (без пароля), а
    // vncExposureWarning из-за выставленного cfg.vncPassword ничего не
    // предупреждал. Теперь ошибка всплывает в старт контейнера (restart +
    // heartbeat-healthcheck сделают её видимой), а не деградирует тихо.
    await storeVncPassword(_cfg.vncPassword, vncPasswordFile);
  }
  const hash = await readHash();
  for (const key of Object.keys(hash)) {
    if (key === SETUP_KEY || !sessions.has(key)) {
      const v = parseEntry(hash[key]);
      if (key === SETUP_KEY && v && v.profile && browserAlive(v.profile)) continue;
      await dropHashKey(key);
    }
  }
  for (const [key] of [...sessions]) {
    if (key !== SETUP_KEY && !browserAlive(sessions.get(key).profileDir)) {
      await stopSessionInner(key);
    }
  }
  cleanupStaleArtifacts();
  startScreenshotCleanup();
}
