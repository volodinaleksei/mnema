// Warning o publikatsii noVNC bez parolya/bind (config.js). Zapusk: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { vncExposureWarning } from "../src/config.js";

test("noVNC bez parolya i bez bind — warning na starte", () => {
  const w = vncExposureWarning({ vncPassword: "", vncBindAddr: "" });
  assert.ok(w && w.includes("VNC_PASSWORD"));
  assert.ok(w.includes("VNC_PUBLISH_BIND"));
});

test("parol' zadan — warninga net", () => {
  assert.equal(vncExposureWarning({ vncPassword: "s3cret", vncBindAddr: "" }), null);
});

test("bind-ogranicheniye zadano — warninga net", () => {
  assert.equal(vncExposureWarning({ vncPassword: "", vncBindAddr: "127.0.0.1" }), null);
});

test("cfg otsutstvuyet — warninga net (ne padaem)", () => {
  assert.equal(vncExposureWarning(null), null);
});