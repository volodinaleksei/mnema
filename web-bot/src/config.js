// Конфигурация web-bot из env.
export function loadConfig() {
  return {
    redisUrl: process.env.REDIS_URL || "redis://redis:6379/0",
    zoomProfileDir: process.env.ZOOM_PROFILE_DIR || "/data/zoom-profile",
    dataDir: process.env.DATA_DIR || "/data",
    botName: process.env.BOT_NAME || "Mnema",
    urlTemplate: process.env.RECORDER_URL_TEMPLATE ||
      "https://app.zoom.us/wc/{meeting_id}/join?pwd={pwd}",
    prejoinSeconds: posInt(process.env.BOT_PREJOIN_SECONDS, 420, 1),
    joinDeadlineMin: posInt(process.env.JOIN_DEADLINE_MIN, 15, 1),
    silenceEndTimeoutMin: posInt(process.env.SILENCE_END_TIMEOUT_MIN, 5, 1),
    // ранний alert оператору: измеренная тишина >= это время после входа
    // (или последнего звука) -> письмо, чтобы успеть вмешаться; 0 — выключено
    silenceAlertMin: int(process.env.SILENCE_ALERT_MIN, 10),
    // автовыход: после включения записи ждём грейс-мин, дальнейший
    // уровень звука ниже порога (dBFS) >= silenceEndTimeoutMin подряд -> Leave
    silenceGraceMin: posInt(process.env.SILENCE_GRACE_MIN, 30, 1),
    // удержание в комнате: если следующая встреча того же Zoom-ID по плану
    // начнётся в пределах lookahead, не выходим по тишине и ждём её
    // фактического начала до start_at + grace; grace=0 — выключено
    roomHoldLookaheadMin: nonNegInt(
      process.env.ROOM_HOLD_LOOKAHEAD_MIN, 30),
    roomHoldGraceMin: nonNegInt(process.env.ROOM_HOLD_GRACE_MIN, 15),
    // порог в dBFS (всегда отрицательный). Раньше `<= 0` пропускало 0,
    // а `> 0` в измеряемом диапазоне бывает редко (0 dBFS = clip),
    // SILENCE_LEVEL_DB=0 делает каждый тик "тишиной" -> автовыход в любой
    // встрече после грейса.
    silenceLevelDb: silenceDb(process.env.SILENCE_LEVEL_DB, -50),
    maxDurationMin: posInt(process.env.BOT_MAX_DURATION_MIN, 360, 1),
    pageReloadRetries: posInt(process.env.PAGE_RELOAD_RETRIES, 2, 0),
    announceEnabled: isAnnounceEnabled(process.env),
    announceWav: process.env.ANNOUNCE_WAV || "templates/announce.wav",
    headful: process.env.HEADFUL === "1",
    captchaWaitMin: posInt(process.env.CAPTCHA_WAIT_MIN, 15, 1),
    chunkFlushMs: posInt(process.env.CHUNK_FLUSH_MS, 5000, 500),
    // молоток живости web-bot на общем /data для watchdog-а в api
    heartbeatFile: process.env.WEBBOT_HEARTBEAT_FILE
      || `${process.env.DATA_DIR || "/data"}/web-bot.heartbeat`,
    vncMaxSlots: posInt(process.env.VNC_MAX_SLOTS, 20, 1),
    vncPublicPortBase: posInt(process.env.VNC_PUBLIC_PORT_BASE, 8080, 1),
    vncScreen: process.env.VNC_SCREEN || "1440x900x24",
    // необязательно: если задано — noVNC зайдёт через VNC-пароль (rfbauth);
    // rfb всегда только на loopback (-localhost), внешний путь — websockify
    vncPassword: process.env.VNC_PASSWORD || "",
    // необязательно: ограничение публикации websockify (напр. 0.0.0.0);
    // пустой — bind на все интерфейсы (текущее поведение docker port-mapping)
    vncBindAddr: process.env.VNC_BIND_ADDR || "",
    // публикация noVNC на хосте: только loopback — безопасный дефолт.
    // VNC_BIND_ADDR — bind внутри контейнера, он не ограничивает host-publish.
    vncPublishBind: process.env.VNC_PUBLISH_BIND || "",
    // disk-guard: меньше этого свободного места на томе /data -> alert, запись
    // продолжается пока может (данные важнее; чанки копятся в памяти)
    minFreeDiskBytes: posInt(process.env.MIN_FREE_DISK_MB, 100, 0) * 1_000_000,
    // AI-fallback нажатия кнопок: гибрид детерминированных правил и
    // DOM/set-of-marks. Секреты LLM в web-bot не передаются — запрос решения
    // уходит на внутренний endpoint api. Скриншоты (vision) и визуальная
    // проверка (verify) по умолчанию выключены из соображений приватности —
    // включаются явно (UI_AI_VISION=1 / UI_AI_VERIFY=1).
    uiAiFallback: boolFlag(process.env.UI_AI_FALLBACK, true),
    uiAiVision: boolFlag(process.env.UI_AI_VISION, false),
    uiAiVerify: boolFlag(process.env.UI_AI_VERIFY, false),
    uiAiTimeoutS: posFloat(process.env.UI_AI_TIMEOUT_S, 8, 1),
    uiAiMaxAttempts: posInt(process.env.UI_AI_MAX_ATTEMPTS, 2, 0),
    uiAiMaxImages: posInt(process.env.UI_AI_MAX_IMAGES, 4, 0),
    // P1-4: X-API-Key во всех HTTP-запросах к api — в apiHeaders(), там же
    // и чтение API_TOKEN (поле cfg.apiKey никто не читал — удалено)
  };
}

// Заголовки всех HTTP-запросов к api (content-type + опциональный X-API-Key).
// пустой contentType (GET) — content-type не ставим.
export function apiHeaders(contentType = "application/json") {
  const h = {};
  if (contentType) h["content-type"] = contentType;
  const key = process.env.INTERNAL_API_TOKEN || process.env.API_TOKEN || "";
  if (key) h["x-api-key"] = key;
  return h;
}

function int(v, d) {
  const n = parseInt(v, 10);
  return Number.isFinite(n) ? n : d;
}

// Целое с нижней границей для ключей, где 0/минус опасны как значение,
// а не как 'выключено': CHUNK_FLUSH_MS=0 даёт setInterval(0) (молоток по
// диску и CDP), BOT_MAX_DURATION_MIN=0 обрывал запись в первую секунду.
// Валидное число — clamp к границе; NaN — default.
function posInt(v, d, min) {
  const n = parseInt(v, 10);
  if (!Number.isFinite(n)) return d;
  return Math.max(min, n);
}

function posFloat(v, d, min) {
  const n = parseFloat(v);
  if (!Number.isFinite(n)) return d;
  return Math.max(min, n);
}

// Целое >= 0: 0 — валидное «выключено» (в отличие от posInt).
function nonNegInt(v, d) {
  const n = parseInt(v, 10);
  if (!Number.isFinite(n)) return d;
  return Math.max(0, n);
}

// dBFS порог: только отрицательный в разумном диапазоне; 0/+/NaN -> default.
function silenceDb(v, d) {
  const n = parseFloat(v);
  if (!Number.isFinite(n) || n >= 0 || n < -120) return d;
  return n;
}

// Вкл/выкл флаг: пустой/нераспознанное -> default; 0/false/off/no -> выкл.
export function boolFlag(v, d = true) {
  const s = String(v ?? "").trim().toLowerCase();
  if (!s) return d;
  if (["0", "false", "off", "no"].includes(s)) return false;
  if (["1", "true", "on", "yes"].includes(s)) return true;
  return d;
}

export function isAnnounceEnabled(env = process.env) {
  return boolFlag(env.ANNOUNCE_ENABLED, true);
}

// Нормализация ссылки-приглашения. Значения URL-энкодятся (аудит
// 12.2026): pwd/meeting_id со спецсимволами (&, #, =) иначе рвут структуру
// URL. Стрелочный replacer — чтобы `$&`/`$1` в пароле не раскрывались как
// группы подмены String.replace.
export function buildJoinUrl(cfg, meetingId, pwd) {
  const mid = encodeURIComponent(String(meetingId ?? ""));
  let url = cfg.urlTemplate.replace("{meeting_id}", () => mid);
  if (pwd) return url.replace("{pwd}", () => encodeURIComponent(String(pwd)));
  // без пароля: снять ВСЮ пару параметр=значение, а не только значение — иначе
  // ".../join?pwd={pwd}" превращается в ".../join{pwd}" (not_started)
  url = url.replace("{pwd}", "");
  url = url.replace(/[?&]pwd=(?=&|$)/, "");
  url = url.replace(/[?&]$/, "");
  return url;
}

// §HT: noVNC без пароля и без bind-ограничения — полный доступ к браузеру
// с залогиненной Zoom-сессией для любого, кто дотянется до опубликованного
// порта. Возвращает текст warning-а для старта (setVncDeps) или null.
export function vncExposureWarning(cfg) {
  if (!cfg) return null;
  if (cfg.vncPassword) return null;
  const bind = String(cfg.vncPublishBind || "").trim();
  if (bind.startsWith("127.") || bind === "localhost:"
      || bind.startsWith("::1") || bind.startsWith("[::1]")) return null;
  return "noVNC is published without a password: anyone who can reach " +
    "port 8080+slot gets full control of the browser with the logged-in " +
    "Zoom session. Set VNC_PASSWORD and/or " +
    "VNC_PUBLISH_BIND=127.0.0.1: with an SSH tunnel.";
}

// Таймаут HTTP-запроса к api: у undici без него default ~300 с, и зависший
// API тормозит конкретную задачу на минуты. Нижний порог — 5 с.
export function apiTimeoutMs(env = process.env) {
  const n = parseInt(env.API_TIMEOUT_MS, 10);
  return Number.isFinite(n) && n >= 5000 ? n : 15000;
}

// Задержка перед попыткой номер attempt (от счётчика 0) при ретраях
// коротких API-запросов; null — попыток больше нет.
export function metaRetryDelayMs(attempt, total = 3) {
  return attempt + 1 >= total ? null : 1000 * (attempt + 1);
}
