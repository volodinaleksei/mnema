// Предупреждение о публикации noVNC без пароля/bind (config.js). Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { vncExposureWarning } from "../src/config.js";

test("noVNC без пароля и без bind — warning на старте", () => {
  const w = vncExposureWarning({ vncPassword: "", vncBindAddr: "" });
  assert.ok(w && w.includes("VNC_PASSWORD"));
  assert.ok(w.includes("VNC_PUBLISH_BIND"));
});

test("пароль задан — warning-а нет", () => {
  assert.equal(vncExposureWarning({ vncPassword: "s3cret", vncBindAddr: "" }), null);
});

test("bind-ограничение задано — warning-а нет", () => {
  assert.equal(vncExposureWarning({ vncPassword: "", vncBindAddr: "127.0.0.1" }), null);
});

test("cfg отсутствует — warning-а нет (не падаем)", () => {
  assert.equal(vncExposureWarning(null), null);
});