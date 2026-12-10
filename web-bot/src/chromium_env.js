// Минимальное окружение для процессов Chromium (аудит P2-13).
//
// Раньше браузер запускался с `env: process.env` / `{ ...process.env, DISPLAY }`:
// в дочерний процесс (и в /proc/<pid>/environ, crash-дампы, DevTools-окружение)
// попадали API_TOKEN, INTERNAL_API_TOKEN, REDIS_URL, SMTP_* и VNC_PASSWORD.
// Для работы headful-браузера под Xvfb нужен только небольшой набор
// переменных, поэтому передаём allowlist, а не всё окружение web-bot.
//
// Список сознательно короткий: секретов в нём быть не должно, а любое имя,
// похожее на секрет, отфильтровывается ещё раз (isSecretEnvKey) — на случай,
// если allowlist когда-нибудь расширят необдуманно.

export const CHROMIUM_ENV_ALLOWLIST = Object.freeze([
  // headful под Xvfb: без DISPLAY Chromium не стартует
  "DISPLAY",
  // запуск helper-процессов, кэши/профили, временные файлы
  "HOME", "PATH", "TMPDIR", "TMP", "TEMP",
  "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
  // локаль/шрифты/часовой пояс (Zoom-страница и метки времени)
  "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ",
  "FONTCONFIG_PATH", "FONTCONFIG_FILE",
  // путь к скачанным браузерам Playwright (не секрет)
  "PLAYWRIGHT_BROWSERS_PATH",
  // исходящий прокси, если он настроен на хосте/в контейнере
  "http_proxy", "https_proxy", "no_proxy",
  "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
  // доверие корпоративным CA (если прокси подменяет TLS)
  "SSL_CERT_FILE", "SSL_CERT_DIR",
]);

// Секретные/служебные имена: токены, пароли, ключи, redis/API/SMTP.
const SECRET_NAME_RE = /TOKEN|PASSWORD|PASSWD|SECRET|(^|_)KEY($|_)/i;
const SECRET_NAMES = new Set(["REDIS_URL", "API_URL", "VNC_PASSWORD"]);

export function isSecretEnvKey(name) {
  return SECRET_NAMES.has(name) || name.startsWith("SMTP_") ||
    SECRET_NAME_RE.test(name);
}

/**
 * Собирает окружение для запуска Chromium.
 *
 * @param {object} [opts]
 * @param {NodeJS.ProcessEnv} [opts.env] окружение-источник (по умолчанию process.env)
 * @param {string} [opts.display] X11-дисплей сессии (перекрывает env.DISPLAY)
 * @returns {Record<string, string>} только allowlist-ключи без секретов
 */
export function chromiumEnv({ env = process.env, display } = {}) {
  const out = {};
  for (const key of CHROMIUM_ENV_ALLOWLIST) {
    const value = env?.[key];
    if (value === undefined || isSecretEnvKey(key)) continue;
    out[key] = value;
  }
  // DISPLAY сессии обязателен и приоритетнее унаследованного (headful под Xvfb)
  if (display) out.DISPLAY = display;
  return out;
}
