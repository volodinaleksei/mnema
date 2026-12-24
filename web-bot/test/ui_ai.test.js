// AI-fallback/визуальная проверка UI: белый список целей, валидация решения
// модели, кропы для VLM и конфиг. Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  goalAllows, validateDecision, planCrops, normalizeLabel,
  aiUiFallback, aiUiObserve, aiConfirmJoined,
  mergeUiAiConfig, resolveUiAiConfig, resetUiAiConfigCache,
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

const UI_AI_ENV = [
  "UI_AI_FALLBACK", "UI_AI_VISION", "UI_AI_VERIFY",
  "UI_AI_TIMEOUT_S", "UI_AI_MAX_ATTEMPTS", "UI_AI_MAX_IMAGES",
];

// Изолирует все UI_AI_* переменные окружения: значения по умолчанию в тесте
// не должны зависеть от окружения хоста/CI.
function withUiAiEnv(overrides, fn) {
  const saved = {};
  for (const name of UI_AI_ENV) {
    saved[name] = process.env[name];
    if (Object.prototype.hasOwnProperty.call(overrides, name)) {
      if (overrides[name] === undefined) delete process.env[name];
      else process.env[name] = overrides[name];
    } else {
      delete process.env[name];
    }
  }
  try {
    return fn();
  } finally {
    for (const name of UI_AI_ENV) {
      if (saved[name] === undefined) delete process.env[name];
      else process.env[name] = saved[name];
    }
  }
}

function fakePage({ frames = [], screenshot } = {}) {
  const stats = { screenshots: 0, waits: [] };
  const page = {
    frames: () => frames,
    viewportSize: () => ({ width: 800, height: 600 }),
    screenshot: async () => {
      stats.screenshots++;
      if (screenshot) return screenshot();
      return Buffer.from("png");
    },
    waitForTimeout: async (ms) => { stats.waits.push(ms); },
  };
  return { page, stats };
}

function fakeFrameForCandidates(cands, { onFill } = {}) {
  return {
    evaluate: async (_fn, arg) => (arg !== undefined ? cands : undefined),
    locator: () => ({
      fill: async (value) => { if (onFill) onFill(value); },
    }),
  };
}

async function withFetchStub(handler, fn, { remoteConfig = null } = {}) {
  resetUiAiConfigCache();
  const saved = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (String(url).endsWith("/api/internal/ui-ai/config")) {
      if (remoteConfig === "error") throw new Error("config unavailable");
      if (remoteConfig) {
        return { ok: true, status: 200, json: async () => remoteConfig };
      }
      return { ok: false, status: 503, json: async () => ({ detail: "off" }) };
    }
    return handler(url, init);
  };
  try {
    return await fn();
  } finally {
    globalThis.fetch = saved;
    resetUiAiConfigCache();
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

test("goalAllows: запрещённое поле отклоняет кандидата даже при разрешённой подписи", () => {
  assert.equal(goalAllows("leave_meeting", {
    label: "Leave", text: "End meeting for all",
  }), false);
  assert.equal(goalAllows("mute_mic", {
    label: "Mute", text: "Unmute my microphone",
  }), false);
  assert.equal(goalAllows("join_meeting", {
    label: "Join", role: "Sign in",
  }), false);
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

test("validateDecision отклоняет boolean/дробный/массивный candidate_id", () => {
  const cands = [{ id: 1, tag: "button", label: "Join" }];
  for (const bad of [true, false, 1.5, [1], null, { id: 1 }]) {
    assert.equal(validateDecision(
      { action: "click", candidate_id: bad }, cands, "join_meeting").ok,
      false);
  }
  assert.equal(validateDecision(
    { action: "click", candidate_id: "1" }, cands, "join_meeting").ok, true);
});

test("validateDecision fill только для текстового поля имени", () => {
  const cands = [{ id: 2, tag: "input", type: "text", role: "", label: "",
    autocomplete: "name" }];
  const ok = validateDecision(
    { action: "fill", candidate_id: 2, value: "MODEL" }, cands, "fill_name",
    "Mnema");
  assert.equal(ok.ok, true);
  assert.equal(ok.decision.value, "Mnema");
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 2, value: "Mnema" }, cands,
    "join_meeting").ok, false);
  const pwd = [{ id: 3, tag: "input", type: "password", label: "Passcode" }];
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 3, value: "x" }, pwd, "fill_name",
    "Mnema").ok, false);
});

test("goalAllows: fill_name-fallback принимает только name-атрибуты", () => {
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", autocomplete: "name" }), true);
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", name: "displayName" }), true);
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", id: "name-input" }), true);
  // голый текстовый input без name-атрибутов больше не принимается
  assert.equal(goalAllows("fill_name", { tag: "input", type: "text" }), false);
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", role: "textbox" }), false);
  // passcode (type=text с подписью) и логин-поля — отклоняются
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", label: "Passcode" }), false);
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", autocomplete: "username" }), false);
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", name: "email" }), false);
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "password", autocomplete: "name" }), false);
  // подпись, совпадающая с regex имени, — основной путь, он не сломан
  assert.equal(goalAllows("fill_name",
    { tag: "input", type: "text", label: "Your Name" }), true);
});

test("validateDecision: fill отклоняет голый текстовый input и passcode", () => {
  const cands = [
    { id: 1, tag: "input", type: "text", role: "", label: "" },
    { id: 2, tag: "input", type: "text", role: "", label: "Passcode" },
    { id: 3, tag: "input", type: "text", role: "", label: "", name: "displayName" },
  ];
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 1, value: "X" }, cands,
    "fill_name", "X").reason, "candidate_not_allowed");
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 2, value: "X" }, cands,
    "fill_name", "X").reason, "candidate_not_allowed");
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 3, value: "X" }, cands,
    "fill_name", "X").ok, true);
});

test("validateDecision fill использует доверенное значение и игнорирует значение модели", () => {
  const cands = [{ id: 2, tag: "input", type: "text", role: "", label: "",
    autocomplete: "name" }];
  const pinned = validateDecision(
    { action: "fill", candidate_id: 2, value: "MODEL" }, cands,
    "fill_name", "  Mnema  ");
  assert.equal(pinned.ok, true);
  assert.equal(pinned.decision.value, "Mnema");
  // пустой/отсутствующий value модели допустим при доверенном значении
  const emptyModel = validateDecision(
    { action: "fill", candidate_id: 2, value: null }, cands,
    "fill_name", "Mnema");
  assert.equal(emptyModel.ok, true);
  assert.equal(emptyModel.decision.value, "Mnema");
  // без доверенного значения модель не может подставить своё значение
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 2, value: "  Model  " }, cands,
    "fill_name", "   ").ok, false);
  assert.equal(validateDecision(
    { action: "fill", candidate_id: 2, value: "" }, cands,
    "fill_name", "   ").ok, false);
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

test("aiUiFallback передаёт доверенное значение и не даёт модели его подменить", async () => {
  const filled = [];
  let body = null;
  let fetches = 0;
  const frame = fakeFrameForCandidates([
    { id: 5, frame: 0, tag: "input", type: "text", role: "", label: "",
      autocomplete: "name" },
  ], { onFill: (v) => filled.push(v) });
  const { page } = fakePage({ frames: [frame] });
  const cfg = {
    uiAiFallback: true, uiAiVision: false, uiAiVerify: false,
    uiAiMaxAttempts: 1, uiAiMaxImages: 1, uiAiTimeoutS: 8,
  };
  await withFetchStub(async (url, init) => {
    fetches++;
    assert.match(String(url), /\/api\/internal\/ui-ai\/decide$/);
    body = JSON.parse(init.body);
    return {
      ok: true, status: 200,
      json: async () => ({ action: "fill", candidate_id: 5, value: "MODEL" }),
    };
  }, async () => {
    const ok = await aiUiFallback(page, cfg, {
      scene: "prejoin", goal: "fill_name", value: "  Mnema  ",
    });
    assert.equal(ok, true);
  });
  assert.equal(fetches, 1);
  assert.equal(body.value, "Mnema");
  assert.deepEqual(filled, ["Mnema"]);
});

test("aiUiFallback не делает скриншоты и fetch без подходящих кандидатов", async () => {
  const frame = fakeFrameForCandidates([
    { id: 1, frame: 0, tag: "button", role: "button",
      label: "Leave", text: "End meeting for all" },
    { id: 2, frame: 0, tag: "button", role: "button",
      label: "Mute", text: "Unmute my microphone" },
  ]);
  const { page, stats } = fakePage({ frames: [frame] });
  const cfg = {
    uiAiFallback: true, uiAiVision: true, uiAiVerify: false,
    uiAiMaxAttempts: 2, uiAiMaxImages: 4, uiAiTimeoutS: 8,
  };
  let fetches = 0;
  await withFetchStub(async () => {
    fetches++;
    throw new Error("fetch не должен вызываться");
  }, async () => {
    const ok = await aiUiFallback(page, cfg, {
      scene: "prejoin", goal: "join_meeting",
    });
    assert.equal(ok, false);
  });
  assert.equal(fetches, 0);
  assert.equal(stats.screenshots, 0);
});

test("aiUiObserve: vision выключен — skipped без скриншота и fetch", async () => {
  const { page, stats } = fakePage({ frames: [] });
  let fetches = 0;
  await withFetchStub(async () => {
    fetches++;
    return null;
  }, async () => {
    const r = await aiUiObserve(page, {
      uiAiFallback: true, uiAiVerify: true, uiAiVision: false, uiAiTimeoutS: 8,
    }, { expectation: "prejoin" });
    assert.equal(r.skipped, true);
    assert.equal(r.checked, false);
    assert.equal(r.reason, "vision_disabled");
  });
  assert.equal(fetches, 0);
  assert.equal(stats.screenshots, 0);
});

test("aiUiObserve: пустой скриншот — skipped no_images без fetch", async () => {
  const { page, stats } = fakePage({
    frames: [],
    screenshot: () => { throw new Error("no screenshot"); },
  });
  let fetches = 0;
  await withFetchStub(async () => {
    fetches++;
    return null;
  }, async () => {
    const r = await aiUiObserve(page, {
      uiAiFallback: true, uiAiVerify: true, uiAiVision: true, uiAiTimeoutS: 8,
    }, { expectation: "prejoin" });
    assert.equal(r.skipped, true);
    assert.equal(r.checked, false);
    assert.equal(r.reason, "no_images");
  });
  assert.equal(fetches, 0);
  assert.equal(stats.screenshots, 1);
});

test("aiConfirmJoined по умолчанию делает одну попытку на вызов", async () => {
  const { page, stats } = fakePage({ frames: [] });
  let fetches = 0;
  const cfg = {
    uiAiFallback: true, uiAiVerify: true, uiAiVision: true, uiAiTimeoutS: 8,
  };
  await withFetchStub(async () => {
    fetches++;
    return {
      ok: true, status: 200,
      json: async () => ({ ok: false, state: "prejoin", confidence: 0.2 }),
    };
  }, async () => {
    const r = await aiConfirmJoined(page, cfg);
    assert.equal(r, false);
  });
  assert.equal(fetches, 1);
  assert.equal(stats.screenshots, 1);
});

test("mergeUiAiConfig: значения из веб-UI перекрывают env, пустые — нет", () => {
  const local = {
    uiAiFallback: true, uiAiVision: false, uiAiVerify: false,
    uiAiTimeoutS: 8, uiAiMaxAttempts: 2, uiAiMaxImages: 4,
  };
  const merged = mergeUiAiConfig(local, {
    fallback: false, vision: true, verify: true,
    timeout_s: 5, max_attempts: 1, max_images: 2,
  });
  assert.equal(merged.uiAiFallback, false);
  assert.equal(merged.uiAiVision, true);
  assert.equal(merged.uiAiVerify, true);
  assert.equal(merged.uiAiTimeoutS, 5);
  assert.equal(merged.uiAiMaxAttempts, 1);
  assert.equal(merged.uiAiMaxImages, 2);

  const partial = mergeUiAiConfig(local, { vision: true, timeout_s: null });
  assert.equal(partial.uiAiVision, true);
  assert.equal(partial.uiAiVerify, false);
  assert.equal(partial.uiAiTimeoutS, 8);
});

test("mergeUiAiConfig: некорректные числа клампятся к безопасным", () => {
  const merged = mergeUiAiConfig({}, {
    timeout_s: 0, max_attempts: -3, max_images: "abc",
  });
  assert.equal(merged.uiAiTimeoutS, 1);
  assert.equal(merged.uiAiMaxAttempts, 0);
  assert.equal(merged.uiAiMaxImages, 4);
});

test("resolveUiAiConfig кэширует ответ API и применяет UI-настройки", async () => {
  resetUiAiConfigCache();
  const saved = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (url) => {
    calls++;
    assert.match(String(url), /\/api\/internal\/ui-ai\/config$/);
    return {
      ok: true, status: 200,
      json: async () => ({
        fallback: false, verify: true, vision: true,
        timeout_s: 5, max_attempts: 1, max_images: 2,
      }),
    };
  };
  try {
    const local = {
      uiAiFallback: true, uiAiVerify: false, uiAiVision: false,
      uiAiTimeoutS: 8, uiAiMaxAttempts: 2, uiAiMaxImages: 4,
    };
    const c1 = await resolveUiAiConfig(local);
    assert.equal(c1.uiAiFallback, false);
    assert.equal(c1.uiAiVerify, true);
    assert.equal(c1.uiAiVision, true);
    assert.equal(c1.uiAiTimeoutS, 5);
    const c2 = await resolveUiAiConfig(local);
    assert.equal(c2.uiAiMaxImages, 2);
    assert.equal(calls, 1);
  } finally {
    globalThis.fetch = saved;
    resetUiAiConfigCache();
  }
});

test("resolveUiAiConfig при недоступном API откатывается на env", async () => {
  resetUiAiConfigCache();
  const local = {
    uiAiFallback: true, uiAiVerify: false, uiAiVision: false,
    uiAiTimeoutS: 8, uiAiMaxAttempts: 2, uiAiMaxImages: 4,
  };
  const c = await withFetchStub(async () => null, async () => {
    return await resolveUiAiConfig(local);
  }, { remoteConfig: "error" });
  assert.equal(c.uiAiFallback, true);
  assert.equal(c.uiAiVision, false);
  assert.equal(c.uiAiTimeoutS, 8);
});

test("resolved-конфиг из UI включает vision, даже если env его выключает", async () => {
  const frame = fakeFrameForCandidates([
    { id: 1, frame: 0, tag: "button", role: "button", label: "Join" },
  ]);
  const { page, stats } = fakePage({ frames: [frame], screenshot: () => Buffer.from("png") });
  const cfg = {
    uiAiFallback: true, uiAiVision: false, uiAiVerify: false,
    uiAiMaxAttempts: 1, uiAiMaxImages: 1, uiAiTimeoutS: 8,
  };
  let decisionBodies = 0;
  await withFetchStub(async (url, init) => {
    if (String(url).endsWith("/api/internal/ui-ai/decide")) {
      decisionBodies++;
      assert.equal(JSON.parse(init.body).images.length, 1);
    }
    return {
      ok: true, status: 200,
      json: async () => ({ action: "click", candidate_id: 1 }),
    };
  }, async () => {
    const ok = await aiUiFallback(page, cfg, {
      scene: "prejoin", goal: "join_meeting",
    });
    assert.equal(ok, true);
  }, { remoteConfig: {
    fallback: true, verify: false, vision: true,
    timeout_s: 8, max_attempts: 1, max_images: 1,
  }});
  assert.equal(decisionBodies, 1);
  assert.ok(stats.screenshots > 0);
});

test("UI_AI_* конфиг: fallback включён, vision/verify выключены по умолчанию", () => {
  const cfg = withUiAiEnv({}, loadConfig);
  assert.equal(cfg.uiAiFallback, true);
  assert.equal(cfg.uiAiVision, false);
  assert.equal(cfg.uiAiVerify, false);
  assert.equal(cfg.uiAiTimeoutS, 8);
  assert.equal(cfg.uiAiMaxAttempts, 2);
  assert.equal(cfg.uiAiMaxImages, 4);
  assert.equal(
    withUiAiEnv({ UI_AI_FALLBACK: "0" }, loadConfig).uiAiFallback, false);
  assert.equal(
    withUiAiEnv({ UI_AI_VERIFY: "1" }, loadConfig).uiAiVerify, true);
  assert.equal(
    withUiAiEnv({ UI_AI_VISION: "1" }, loadConfig).uiAiVision, true);
  assert.equal(
    withUiAiEnv({ UI_AI_TIMEOUT_S: "0" }, loadConfig).uiAiTimeoutS, 1);
});
