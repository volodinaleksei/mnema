// x11vncArgsFor: fail-closed логика пароля rfb (аудит 12.2026). Запуск:
// node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { x11vncArgsFor } from "../src/vnc_guard.js";

const SESS = { displayNum: 99, rfbPort: 5999, wsPort: 6080 };

test("без пароля — -nopw (rfb и так заперт на loopback)", () => {
  const args = x11vncArgsFor(SESS, "", null);
  assert.ok(args.includes("-nopw"));
  assert.ok(!args.includes("-rfbauth"));
  assert.ok(args.includes("-localhost"));
});

test("пароль задан и файл записан — -rfbauth с файлом", () => {
  const args = x11vncArgsFor(SESS, "sekrit", "/tmp/mnema-vnc.passwd");
  assert.ok(args.includes("-rfbauth"));
  assert.ok(args.includes("/tmp/mnema-vnc.passwd"));
  assert.ok(!args.includes("-nopw"));
});

test("пароль задан, но файл не записан — бросаем, а не стартуем с -nopw", () => {
  // старый код: cfg.vncPassword truthy + vncPasswordFile null -> -nopw и
  // vncExposureWarning молчал (проверял cfg.vncPassword) — тихий fail-open
  assert.throws(() => x11vncArgsFor(SESS, "sekrit", null), /без пароля/);
});
