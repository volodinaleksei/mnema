// P2-13: Chromium запускается с минимальным allowlist-окружением, без секретов
// web-bot (API_TOKEN, INTERNAL_API_TOKEN, REDIS_URL, SMTP_*, VNC_PASSWORD).
// Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  CHROMIUM_ENV_ALLOWLIST, chromiumEnv, isSecretEnvKey,
} from "../src/chromium_env.js";

test("chromiumEnv: возвращает только allowlist-ключи", () => {
  const env = {
    DISPLAY: ":99", HOME: "/home/mnema", PATH: "/usr/bin",
    TMPDIR: "/tmp", FOO: "bar", ZOOM_PROFILE_DIR: "/data/zoom-profile",
  };
  assert.deepEqual(chromiumEnv({ env }), {
    DISPLAY: ":99", HOME: "/home/mnema", PATH: "/usr/bin", TMPDIR: "/tmp",
  });
});

test("chromiumEnv: секреты process.env в браузер не попадают", () => {
  const secrets = {
    API_TOKEN: "tok", INTERNAL_API_TOKEN: "itok", REDIS_URL: "redis://r:6379/0",
    SMTP_PASSWORD: "smtp-pass", VNC_PASSWORD: "vnc-pass",
    MY_SECRET: "s", PRIVATE_KEY: "k", API_URL: "http://api:8000",
  };
  const out = chromiumEnv({ env: { ...secrets, DISPLAY: ":99" } });
  assert.deepEqual(out, { DISPLAY: ":99" });
  for (const key of Object.keys(secrets)) assert.equal(out[key], undefined);
});

test("chromiumEnv: display параметра перекрывает env.DISPLAY", () => {
  const out = chromiumEnv({ env: { DISPLAY: ":99" }, display: ":101" });
  assert.equal(out.DISPLAY, ":101");
});

test("chromiumEnv: DISPLAY сохраняется при наличии в env", () => {
  assert.equal(chromiumEnv({ env: { DISPLAY: ":99" } }).DISPLAY, ":99");
});

test("chromiumEnv: display добавляет DISPLAY при отсутствии в env", () => {
  const out = chromiumEnv({ env: { HOME: "/home/mnema" }, display: ":99" });
  assert.deepEqual(out, { HOME: "/home/mnema", DISPLAY: ":99" });
});

test("chromiumEnv: пустое env — пустой объект (не падаем)", () => {
  assert.deepEqual(chromiumEnv({ env: {} }), {});
  assert.deepEqual(chromiumEnv({ env: null }), {});
});

test("chromiumEnv: undefined-значения пропускаются, пустые — сохраняются", () => {
  const out = chromiumEnv({ env: { HOME: undefined, TZ: "", LANG: "ru_RU.UTF-8" } });
  assert.deepEqual(out, { TZ: "", LANG: "ru_RU.UTF-8" });
});

test("chromiumEnv: proxy-переменные передаются", () => {
  const out = chromiumEnv({ env: { http_proxy: "http://proxy:3128",
                                    HTTPS_PROXY: "http://proxy:3128",
                                    NO_PROXY: "localhost" } });
  assert.deepEqual(out, { http_proxy: "http://proxy:3128",
                          HTTPS_PROXY: "http://proxy:3128",
                          NO_PROXY: "localhost" });
});

test("isSecretEnvKey: токены/пароли/ключи/smtp/redis — секреты", () => {
  for (const key of ["API_TOKEN", "INTERNAL_API_TOKEN", "SMTP_HOST",
                     "SMTP_PASSWORD", "SMTP_USER", "VNC_PASSWORD", "REDIS_URL",
                     "GITHUB_TOKEN", "MY_API_KEY", "PRIVATE_KEY", "HF_TOKEN",
                     "DB_PASSWORD"]) {
    assert.equal(isSecretEnvKey(key), true, key);
  }
});

test("isSecretEnvKey: обычные переменные окружения — не секреты", () => {
  for (const key of ["DISPLAY", "HOME", "PATH", "TMPDIR", "LANG", "TZ",
                     "http_proxy", "NO_PROXY", "PLAYWRIGHT_BROWSERS_PATH",
                     "XDG_RUNTIME_DIR", "FONTCONFIG_PATH"]) {
    assert.equal(isSecretEnvKey(key), false, key);
  }
});

test("allowlist не содержит секретных имён", () => {
  for (const key of CHROMIUM_ENV_ALLOWLIST) assert.equal(isSecretEnvKey(key), false, key);
});
