// AI-fallback/визуальная проверка UI: белый список целей, валидация решения
// модели, кропы для VLM и конфиг. Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  goalAllows, validateDecision, planCrops, normalizeLabel,
} from "../src/ui_ai.js";
import { loadConfig } from "../src/config.js";

function withEnv(name, value, fn) {
  const saved = process.env[name];
  if (value === undefined) delete process.env[name];
  else process.env[name] = value;
  try {
    return fn();
  } finally {
    if (saved === undefined) delete process.env[name];
    else process.env[name] = saved;
  }
}

test("normalizeLabel схлопывает пробелы и режет длину", () => {
  assert.equal(normalizeLabel("  Join   meeting \n"), "Join meeting");
  assert.equal(normalizeLabel("x".repeat(300)).length, 160);
  assert.equal(normalizeLabel(null), "");
});

test("goalAllows: mute_mic не нажимает Unmute и капчу", () => {
  assert.equal(goalAllows("mute_mic", { label: "Mute my microphone" }), true);
  assert.equal(goalAllows("mute_mic", { label: "Unmute my microphone" }), false);
  assert.equal(goalAllows("mute_mic", { label: "I'm not a robot" }), false);
});

test("goalAllows: Join не путается с компьютерным звуком", () => {
  assert.equal(goalAllows("join_meeting", { label: "Join" }), true);
  assert.equal(
    goalAllows("join_meeting", { label: "Join with computer audio" }), false);
  assert.equal(goalAllows("audio_route", {
    label: "Join with computer audio" }), true);
});

test("goalAllows: End for all только для подтверждения выхода", () => {
  const c = { label: "End meeting for all" };
  assert.equal(goalAllows("leave_meeting", c), false);
  assert.equal(goalAllows("confirm_leave", c), true);
});

test("goalAllows: login/sign in заблокированы всегда", () => {
  assert.equal(goalAllows("leave_meeting", { label: "Sign in" }), false);
  assert.equal(goalAllows("leave_meeting", { label: "Log in" }), false);
});

test("validateDecision принимает клик по разрешённому кандидату", () => {
  const cands = [{ id: 7, tag: "button", role: "button", label: "Join" }];
  const r = validateDecision(
    { action: "click", candidate_id: 7, reason: "join" }, cands, "join_meeting");
  assert.equal(r.ok, true);
  assert.equal(r.decision.action, "click");
  assert.equal(r.decision.candidate.id, 7);
});

test("validateDecision отклоняет чужой id и запрещённую подпись", () => {
  const cands = [{ id: 1, tag: "button", label: "End meeting for all" }];
  assert.equal(validateDecision(
    { action: "click", candidate_id: 99 }, cands, "confirm_leave").ok, false);
  assert.equal(validateDecision(
    { action: "click", candidate_id: 1 }, cands, "leave_meeting").reason,
    "candidate_not_allowed");
});

test("validateDecision fill только для текстового поля имени", () => {
  const cands = [{ id: 2, tag: "input", type: "text", role: "", label: "" }];
  const ok = validateDecision(
    { action: "fill", candidate_id: 2, value: "Mnema" }, cands, "fill_name");
  assert.equal(ok.ok, true);
  assert.equal(ok.decision.value, "Mnema");
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 2, value: "Mnema" }, cands,
    "join_meeting").ok, false);
  const pwd = [{ id: 3, tag: "input", type: "password", label: "Passcode" }];
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 3, value: "x" }, pwd, "fill_name").ok,
    false);
});

test("validateDecision none допустим без кандидата", () => {
  const r = validateDecision({ action: "none" }, [], "mute_mic");
  assert.equal(r.ok, true);
  assert.equal(r.decision.action, "none");
});

test("planCrops приоритизирует совпадающих с целью и клампится", () => {
  const cands = [
    { id: 1, x: 10, y: 10, w: 80, h: 30, label: "Something else" },
    { id: 2, x: 1300, y: 850, w: 100, h: 40, label: "Join" },
  ];
  const crops = planCrops(cands, "join_meeting", 1, {
    width: 1440, height: 900,
  });
  assert.equal(crops.length, 1);
  assert.ok(crops[0].x >= 0 && crops[0].y >= 0);
  assert.ok(crops[0].x + crops[0].width <= 1440);
  assert.ok(crops[0].y + crops[0].height <= 900);
});

test("planCrops пропускает нулевые прямоугольники и дубли", () => {
  const cands = [
    { id: 1, x: 10, y: 10, w: 0, h: 10, label: "Join" },
    { id: 2, x: 20, y: 20, w: 80, h: 30, label: "Join" },
  ];
  const crops = planCrops(cands, "join_meeting", 3, {
    width: 800, height: 600,
  });
  assert.equal(crops.length, 1);
});

test("UI_AI_* конфиг: включённые по умолчанию и выключаемые env", () => {
  const cfg = withEnv("UI_AI_FALLBACK", undefined, loadConfig);
  assert.equal(cfg.uiAiFallback, true);
  assert.equal(cfg.uiAiVision, true);
  assert.equal(cfg.uiAiVerify, true);
  assert.equal(cfg.uiAiTimeoutS, 8);
  assert.equal(cfg.uiAiMaxAttempts, 2);
  assert.equal(cfg.uiAiMaxImages, 4);
  assert.equal(withEnv("UI_AI_FALLBACK", "0", loadConfig).uiAiFallback, false);
  assert.equal(withEnv("UI_AI_VERIFY", "0", loadConfig).uiAiVerify, false);
  assert.equal(withEnv("UI_AI_TIMEOUT_S", "0", loadConfig).uiAiTimeoutS, 1);
});
