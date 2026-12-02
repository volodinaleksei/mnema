// Предупреждение о публикации noVNC без пароля (config.js). Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { vncExposureWarning } from "../src/config.js";

test("noVNC без пароля и без loopback-publish — warning на старте", () => {
  const w = vncExposureWarning({ vncPassword: "", vncPublishBind: "" });
  assert.ok(w && w.includes("VNC_PASSWORD"));
  assert.ok(w.includes("VNC_PUBLISH_BIND"));
});

test("пароль задан — warning-а нет", () => {
  assert.equal(vncExposureWarning({ vncPassword: "s3cret",
                                    vncPublishBind: "" }), null);
});

test("loopback publish — warning-а нет", () => {
  assert.equal(vncExposureWarning({ vncPassword: "",
                                    vncPublishBind: "127.0.0.1:" }), null);
});

test("VNC_BIND_ADDR внутри контейнера не считается защитой", () => {
  const w = vncExposureWarning({ vncPassword: "",
                                 vncPublishBind: "0.0.0.0:",
                                 vncBindAddr: "127.0.0.1" });
  assert.ok(w);
});

test("cfg отсутствует — warning-а нет (не падаем)", () => {
  assert.equal(vncExposureWarning(null), null);
});
