// AI-fallback нажатия кнопок в браузере: DOM-кандидаты + set-of-marks
// скриншоты -> решение локальной LLM/VLM через внутренний endpoint api.
// Детерминированные правила остаются основным путём; модуль вызывается
// только когда они не сработали, и всегда проверяет ответ модели по белому
// списку целей/подписей перед выполнением клика.
import { apiHeaders } from "./config.js";

// Цели и допустимые подписи/роли кандидатов (defense-in-depth поверх промпта:
// модель не может вернуть клик по «End for all»/капче/логину или произвольному
// элементу). Совпадает с белым списком GOALS в mnema/core/ui_ai.py.
export const GOAL_ALLOW = {
  accept_cookies: /cookie|принять|accept/i,
  join_from_browser: /join from browser|войти из браузера/i,
  join_meeting: /^(join|присоединиться)$|join meeting|присоединиться к/i,
  fill_name: /name|имя|display/i,
  audio_route: /join( with)?( computer)? audio|войти с компьютер|add audio|добавить аудио|start audio/i,
  mute_mic: /mute( my)? microphone|выключить микрофон|отключить микрофон|^mute$/i,
  leave_meeting: /leave|выйти|покинуть|оставить|^end$|end meeting|завершить|закончить/i,
  confirm_leave: /leave meeting|leave this meeting|disconnect|end meeting|end for all|end all meetings|выйти|покинуть|отцепиться|завершить|закончить/i,
  exit_dialog: /^(exit|выйти|выход)$/i,
};

// Опасные/неавтоматизируемые цели: капчу и логин модель не трогает никогда (§12).
const BANNED_LABEL = /captcha|recaptcha|robot|verify you are human|i'?m not a robot|sign in|log in|login|войти в аккаунт|забыли пароль/i;
const DANGEROUS_END = /end for all|end all meetings|end meeting for all|завершить.*всех|закончить.*всех/i;
const MIC_UNMUTE = /unmute|start audio|включить микрофон|подключить микрофон/i;
// Атрибуты поля имени для fill_name-fallback (аудит): одного голого
// текстового input недостаточно — на экране «введите код доступа» passcode
// часто type=text, и его подпись не совпадает с regex имени. Разрешаем
// только name-признаки (autocomplete="name", name/id с name); логин/
// парольные поля исключаем явно — username/email тоже матчат /name/.
const NAME_FIELD_OK = /name|имя|display/i;
const NAME_FIELD_BAN = /user|login|log_?in|e-?mail|pass|code|search|comment|topic|message/i;

const MAX_CANDIDATES = 60;
const MAX_LABEL_CHARS = 160;

export function normalizeLabel(s) {
  return String(s || "").replace(/\s+/g, " ").trim().slice(0, MAX_LABEL_CHARS);
}

export function goalAllows(goal, candidate) {
  if (!candidate || typeof candidate !== "object") return false;
  const fields = [candidate.label, candidate.text, candidate.role]
    .map((v) => normalizeLabel(v))
    .filter(Boolean);
  // Проверяем каждое непустое поле отдельно: разрешённая подпись кнопки не
  // должна пропускать запрещённый текст/роль в соседнем поле кандидата.
  for (const label of fields) {
    if (BANNED_LABEL.test(label)) return false;
    if (goal === "mute_mic" && MIC_UNMUTE.test(label)) return false;
    // «End for all» допустим только как подтверждение выхода, не как шаг 1.
    if (goal !== "confirm_leave" && DANGEROUS_END.test(label)) return false;
  }
  const re = GOAL_ALLOW[goal];
  if (!re) return false;
  if (fields.some((label) => re.test(label))) return true;
  // Поля ввода имени могут иметь пустую подпись, но только при name-
  // атрибутах: голый текстовый input (passcode/поиск/тема) не принимаем.
  if (goal === "fill_name") {
    const tag = String(candidate.tag || "").toLowerCase();
    const type = String(candidate.type || "").toLowerCase();
    if (!((tag === "input" || candidate.role === "textbox") && type !== "password"))
      return false;
    const attrs = `${candidate.autocomplete || ""} ${candidate.name || ""} ${candidate.id || ""}`;
    if (NAME_FIELD_BAN.test(attrs)
        || NAME_FIELD_BAN.test(normalizeLabel(candidate.label))
        || NAME_FIELD_BAN.test(normalizeLabel(candidate.text))) return false;
    return NAME_FIELD_OK.test(attrs);
  }
  return false;
}

export function validateDecision(
  decision, candidates, goal, trustedValue = null) {
  if (!decision || typeof decision !== "object") {
    return { ok: false, reason: "bad_decision" };
  }
  const action = String(decision.action || "").toLowerCase();
  if (!["click", "fill", "none"].includes(action)) {
    return { ok: false, reason: "bad_action" };
  }
  if (action === "none") {
    return { ok: true, decision: { action: "none" } };
  }
  const byId = new Map((candidates || []).map((c) => [Number(c.id), c]));
  const rawId = decision.candidate_id;
  let cid;
  if (typeof rawId === "number" && Number.isInteger(rawId)) {
    cid = rawId;
  } else if (typeof rawId === "string" && /^-?\d+$/.test(rawId.trim())) {
    cid = Number(rawId.trim());
  } else {
    return { ok: false, reason: "bad_candidate_id" };
  }
  if (!byId.has(cid)) {
    return { ok: false, reason: "unknown_candidate" };
  }
  const cand = byId.get(cid);
  if (action === "fill" && goal !== "fill_name") {
    return { ok: false, reason: "fill_not_allowed" };
  }
  if (!goalAllows(goal, cand)) {
    return { ok: false, reason: "candidate_not_allowed" };
  }
  let value = null;
  if (action === "fill") {
    if (cand.tag !== "input" && cand.role !== "textbox") {
      return { ok: false, reason: "not_an_input" };
    }
    if (String(cand.type || "").toLowerCase() === "password") {
      return { ok: false, reason: "password_blocked" };
    }
    // Доверенное значение (из конфига/кода) приоритетнее ответа модели:
    // модель не может подменить имя или требовать непустой value в ответе.
    const trusted = typeof trustedValue === "string"
      ? trustedValue.trim()
      : "";
    if (!trusted) {
      // Аудит 12.2026: значение принимается только от вызывающей стороны
      // (cfg.botName); value от модели — недоверенный ввод (инъекция со
      // страницы/стенограммы), симметрично серверному validate_decision.
      return { ok: false, reason: "untrusted_fill_value" };
    }
    value = trusted;
  }
  return {
    ok: true,
    decision: { action, candidate: cand, value, reason: decision.reason || "" },
  };
}

// Куда смотреть VLM помимо общего экрана: увеличенные области вокруг
// кандидатов, сначала совпадающих с целью (остальные — как запас).
export function planCrops(candidates, goal, maxCrops, viewport) {
  const vw = Math.max(1, Number(viewport?.width) || 1);
  const vh = Math.max(1, Number(viewport?.height) || 1);
  const list = [];
  const sorted = [...(candidates || [])].sort((a, b) => {
    const ag = goalAllows(goal, a) ? 0 : 1;
    const bg = goalAllows(goal, b) ? 0 : 1;
    if (ag !== bg) return ag - bg;
    return (Number(b.w) * Number(b.h)) - (Number(a.w) * Number(a.h));
  });
  for (const c of sorted) {
    if (list.length >= maxCrops) break;
    const x0 = Number(c.pageX ?? c.x ?? 0);
    const y0 = Number(c.pageY ?? c.y ?? 0);
    const cw = Number(c.w ?? 0);
    const ch = Number(c.h ?? 0);
    if (!(cw > 0 && ch > 0)) continue;
    const pad = 60;
    const x = Math.max(0, Math.floor(x0 - pad));
    const y = Math.max(0, Math.floor(y0 - pad));
    const width = Math.min(vw - x, Math.ceil(cw + pad * 2));
    const height = Math.min(vh - y, Math.ceil(ch + pad * 2));
    if (width < 20 || height < 20) continue;
    const dup = list.some((r) =>
      Math.abs(r.x - x) < width / 2 && Math.abs(r.y - y) < height / 2
      && Math.abs(r.width - width) < width / 2
      && Math.abs(r.height - height) < height / 2);
    if (dup) continue;
    list.push({ x, y, width, height });
  }
  return list;
}

// --- браузерная часть -------------------------------------------------------

async function collectFrameCandidates(frame, frameIndex, startId) {
  return frame.evaluate(({ start, max }) => {
    const out = [];
    let id = start;
    const sel = 'button, a, [role="button"], [role="link"], [role="menuitem"], ' +
      'input:not([type="hidden"]), textarea, select';
    const seen = new Set();
    for (const el of document.querySelectorAll(sel)) {
      if (out.length >= max) break;
      if (!(el instanceof HTMLElement) || seen.has(el)) continue;
      seen.add(el);
      const r = el.getBoundingClientRect();
      if (!(r.width > 0 && r.height > 0)) continue;
      if (r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth) continue;
      const st = getComputedStyle(el);
      if (st.visibility === "hidden" || st.display === "none" || Number(st.opacity) === 0) continue;
      if (el.disabled || el.getAttribute("aria-disabled") === "true") continue;
      const tag = el.tagName.toLowerCase();
      const role = (el.getAttribute("role") || "").toLowerCase();
      const label = [
        el.getAttribute("aria-label"), el.getAttribute("title"),
        el.getAttribute("placeholder"), el.getAttribute("alt"),
        el.textContent,
      ].find((v) => v && v.trim()) || "";
      const text = (el.textContent || "").replace(/\s+/g, " ").trim();
      const cid = id++;
      el.setAttribute("data-mnema-ai-id", String(cid));
      out.push({
        id: cid, frame: frameIndex, role, tag,
        type: (el.getAttribute("type") || "").toLowerCase(),
        label: label.replace(/\s+/g, " ").trim().slice(0, 160),
        text: text.slice(0, 160),
        // name-атрибуты для fill_name-fallback: по одному input без подписи
        // поле имени не опознаётся (аудит)
        autocomplete: (el.getAttribute("autocomplete") || "").toLowerCase(),
        name: el.getAttribute("name") || "",
        id: el.id || "",
        x: r.left, y: r.top, w: r.width, h: r.height,
      });
    }
    return out;
  }, { start: startId, max: MAX_CANDIDATES });
}

async function framePageOffset(frame) {
  let x = 0;
  let y = 0;
  let cur = frame;
  while (cur && cur.parentFrame && cur.parentFrame()) {
    try {
      const el = await cur.frameElement();
      if (!el) break;
      const box = await el.boundingBox();
      if (!box) break;
      x += box.x;
      y += box.y;
    } catch { break; }
    cur = cur.parentFrame();
  }
  return { x, y };
}

export async function collectCandidates(page) {
  let nextId = 1;
  const all = [];
  const frames = page.frames();
  for (let i = 0; i < frames.length && all.length < MAX_CANDIDATES; i++) {
    const part = await collectFrameCandidates(
      frames[i], i, nextId).catch(() => []);
    for (const c of part) {
      if (all.length >= MAX_CANDIDATES) break;
      all.push(c);
    }
    if (part.length) nextId = Math.max(nextId, ...part.map((c) => c.id)) + 1;
  }
  return all;
}

export async function clearMarks(page) {
  for (const fr of page.frames()) {
    await fr.evaluate(() => {
      for (const el of document.querySelectorAll("[data-mnema-ai-id]"))
        el.removeAttribute("data-mnema-ai-id");
      for (const el of document.querySelectorAll("[data-mnema-ai-mark]"))
        el.remove();
    }).catch(() => {});
  }
}

async function drawMarks(page, candidates) {
  const byFrame = new Map();
  for (const c of candidates) {
    if (!byFrame.has(c.frame)) byFrame.set(c.frame, []);
    byFrame.get(c.frame).push(c);
  }
  const frames = page.frames();
  for (const [fi, list] of byFrame) {
    const fr = frames[fi];
    if (!fr) continue;
    await fr.evaluate((cands) => {
      for (const c of cands) {
        const box = document.createElement("div");
        box.setAttribute("data-mnema-ai-mark", "1");
        box.style.cssText = "position:fixed;pointer-events:none;z-index:2147483647;" +
          "border:2px solid #ff2d55;box-sizing:border-box;" +
          `left:${c.x}px;top:${c.y}px;width:${c.w}px;height:${c.h}px;`;
        const tag = document.createElement("div");
        tag.textContent = String(c.id);
        tag.style.cssText = "position:absolute;left:-2px;top:-2px;background:#ff2d55;" +
          "color:#fff;font:bold 12px/16px sans-serif;padding:0 4px;";
        box.appendChild(tag);
        document.documentElement.appendChild(box);
      }
    }, list).catch(() => {});
  }
}

export async function captureUiImages(page, candidates, goal, maxImages) {
  if (!(maxImages > 0)) return [];
  const vp = page.viewportSize() || { width: 1440, height: 900 };
  const offsets = new Map();
  const frames = page.frames();
  for (let i = 0; i < frames.length; i++) {
    offsets.set(i, await framePageOffset(frames[i]).catch(() => ({ x: 0, y: 0 })));
  }
  const withPage = candidates.map((c) => {
    const off = offsets.get(c.frame) || { x: 0, y: 0 };
    return { ...c, pageX: c.x + off.x, pageY: c.y + off.y };
  });
  const images = [];
  try {
    await drawMarks(page, candidates);
    await page.waitForTimeout(80);
    const full = await page.screenshot({ type: "png" });
    images.push({ mime: "image/png", b64: full.toString("base64") });
    const crops = planCrops(withPage, goal, Math.min(maxImages - 1, 3), vp);
    for (const clip of crops) {
      try {
        const buf = await page.screenshot({ type: "png", clip });
        images.push({ mime: "image/png", b64: buf.toString("base64") });
      } catch { /* клип вне экрана — пропускаем */ }
    }
  } catch { /* скриншот не критичен: остаётся DOM-fallback */ }
  finally {
    // Убираем только визуальные рамки; data-mnema-ai-id остаются на
    // элементах до клика (клик ищет кандидата по этому атрибуту).
    for (const fr of page.frames()) {
      await fr.evaluate(() => {
        for (const el of document.querySelectorAll("[data-mnema-ai-mark]"))
          el.remove();
      }).catch(() => {});
    }
  }
  return images;
}

async function clickCandidate(page, candidate) {
  const fr = page.frames()[candidate.frame];
  if (!fr) return false;
  return fr.evaluate((cid) => {
    const el = document.querySelector(`[data-mnema-ai-id="${cid}"]`);
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const opts = { bubbles: true, cancelable: true, view: window,
      clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, button: 0 };
    for (const type of ["pointerover", "pointerenter", "pointerdown", "pointerup",
                        "pointerout", "mouseover", "mousedown", "mouseup", "click"]) {
      const ev = type.startsWith("pointer")
        ? new PointerEvent(type, { ...opts, pointerId: 1, isPrimary: true })
        : new MouseEvent(type, opts);
      el.dispatchEvent(ev);
    }
    return true;
  }, candidate.id).catch(() => false);
}

async function fillCandidate(page, candidate, value) {
  const fr = page.frames()[candidate.frame];
  if (!fr) return false;
  const loc = fr.locator(`[data-mnema-ai-id="${candidate.id}"]`);
  try {
    await loc.fill(value, { timeout: 4000 });
    return true;
  } catch {
    return false;
  }
}

// Настройки AI-контроля живут в веб-интерфейсе (settings overlay в API).
// web-bot получает эффективные значения с коротким кэшем, чтобы переключатели
// и лимиты применялись без перезапуска контейнера; при недоступности API
// используется локальный env (cfg).
export const UI_AI_CONFIG_TTL_MS = 5000;
let uiAiConfigCache = { at: 0, remote: null };

export function resetUiAiConfigCache() {
  uiAiConfigCache = { at: 0, remote: null };
}

function pickRemote(value, fallback) {
  return value === undefined || value === null ? fallback : value;
}

export function mergeUiAiConfig(localCfg, remote) {
  const base = localCfg || {};
  const out = {
    ...base,
    uiAiFallback: pickRemote(remote?.fallback, base.uiAiFallback ?? true),
    uiAiVerify: pickRemote(remote?.verify, base.uiAiVerify ?? false),
    uiAiVision: pickRemote(remote?.vision, base.uiAiVision ?? false),
    uiAiTimeoutS: pickRemote(remote?.timeout_s, base.uiAiTimeoutS ?? 8),
    uiAiMaxAttempts: pickRemote(remote?.max_attempts, base.uiAiMaxAttempts ?? 2),
    uiAiMaxImages: pickRemote(remote?.max_images, base.uiAiMaxImages ?? 4),
  };
  out.uiAiFallback = !!out.uiAiFallback;
  out.uiAiVerify = !!out.uiAiVerify;
  out.uiAiVision = !!out.uiAiVision;
  const timeout = Number(out.uiAiTimeoutS);
  out.uiAiTimeoutS = Number.isFinite(timeout) ? Math.max(1, timeout) : 8;
  const attempts = Number(out.uiAiMaxAttempts);
  out.uiAiMaxAttempts = Number.isFinite(attempts) ? Math.max(0, Math.trunc(attempts)) : 2;
  const images = Number(out.uiAiMaxImages);
  out.uiAiMaxImages = Number.isFinite(images) ? Math.max(0, Math.trunc(images)) : 4;
  return out;
}

export async function resolveUiAiConfig(cfg) {
  if (!cfg) return cfg;
  const now = Date.now();
  if (uiAiConfigCache.at && now - uiAiConfigCache.at < UI_AI_CONFIG_TTL_MS) {
    return mergeUiAiConfig(cfg, uiAiConfigCache.remote);
  }
  let remote = null;
  try {
    const api = process.env.API_URL || "http://api:8000";
    const r = await fetch(`${api}/api/internal/ui-ai/config`, {
      method: "GET",
      headers: apiHeaders(""),
      signal: AbortSignal.timeout(1500),
    });
    if (r && r.ok) remote = await r.json().catch(() => null);
  } catch { /* API недоступен — остаёмся на env-настройках */ }
  uiAiConfigCache = { at: Date.now(), remote };
  return mergeUiAiConfig(cfg, remote);
}

function internalApiTimeoutMs(cfg) {
  // Не ограничиваем общим apiTimeoutMs(): серверный бюджет UI_AI_TIMEOUT_S
  // покрывает vision+text вместе, а +2 с нужны на приём ответа.
  return Math.max(1000, (cfg.uiAiTimeoutS || 8) * 1000 + 2000);
}

async function requestDecision(
  cfg, scene, goal, candidates, images, value = null) {
  const api = process.env.API_URL || "http://api:8000";
  const trustedValue = typeof value === "string" ? value.trim() || null : null;
  let r;
  try {
    r = await fetch(`${api}/api/internal/ui-ai/decide`, {
      method: "POST",
      headers: apiHeaders("application/json"),
      body: JSON.stringify({
        scene, goal, candidates,
        images: images || [],
        value: trustedValue,
      }),
      signal: AbortSignal.timeout(internalApiTimeoutMs(cfg)),
    });
  } catch {
    return null;
  }
  if (!r.ok) return null;
  return await r.json().catch(() => null);
}

async function screenshotPayload(page) {
  try {
    const buf = await page.screenshot({ type: "png" });
    return [{ mime: "image/png", b64: buf.toString("base64") }];
  } catch {
    return [];
  }
}

// Визуальная проверка экрана через VLM/LLM. checked=true означает, что модель
// реально дала вердикт; при недоступности LLM/API вызывающий код продолжает
// стандартный путь (skipped/ok=true), чтобы не блокировать запись.
export async function aiUiObserve(page, cfg, opts, onEvent = () => {}) {
  const conf = await resolveUiAiConfig(cfg);
  if (!conf || !conf.uiAiFallback || conf.uiAiVerify === false) {
    return { ok: true, skipped: true, checked: false, reason: "disabled" };
  }
  if (!conf.uiAiVision) {
    return { ok: true, skipped: true, checked: false, reason: "vision_disabled" };
  }
  const { expectation, domHints = "" } = opts || {};
  const images = await screenshotPayload(page);
  if (!images.length) {
    return { ok: true, skipped: true, checked: false, reason: "no_images" };
  }
  const api = process.env.API_URL || "http://api:8000";
  let r;
  try {
    r = await fetch(`${api}/api/internal/ui-ai/observe`, {
      method: "POST",
      headers: apiHeaders("application/json"),
      body: JSON.stringify({ expectation, dom_hints: domHints, images }),
      signal: AbortSignal.timeout(internalApiTimeoutMs(conf)),
    });
  } catch (e) {
    onEvent("ai_ui_observe", `${expectation}: проверка недоступна (${e.message || "network"})`);
    return { ok: true, skipped: true, checked: false, reason: "network" };
  }
  if (!r.ok) {
    onEvent("ai_ui_observe", `${expectation}: проверка не выполнена (HTTP ${r.status})`);
    return { ok: true, skipped: true, checked: false, reason: `http_${r.status}` };
  }
  const res = await r.json().catch(() => null);
  if (!res) {
    onEvent("ai_ui_observe", `${expectation}: пустой ответ проверки`);
    return { ok: true, skipped: true, checked: false, reason: "bad_json" };
  }
  if (res.skipped) {
    onEvent("ai_ui_observe", `${expectation}: проверка пропущена (${res.reason || "skipped"})`);
    return { ...res, ok: true, checked: false };
  }
  const ok = !!res.ok;
  const confText = res.confidence != null ? ` conf=${Number(res.confidence).toFixed(2)}` : "";
  onEvent("ai_ui_observe",
    `${expectation}: ${ok ? "ОК" : "НЕ ОК"} state=${res.state || "unknown"}${confText}` +
    (res.reason ? ` — ${String(res.reason).slice(0, 160)}` : ""));
  return { ...res, ok, checked: true };
}

// Подтвердить вход по скриншоту: VLM должен увидеть окно идущей встречи Zoom.
// false — только если модель реально ответила «не вижу встречу» (по умолчанию
// одна попытка на вызов: внешний цикл считает отказы до 3; недоступность
// проверки не блокирует запись).
export async function aiConfirmJoined(page, cfg, onEvent = () => {}, attempts = 1) {
  const conf = await resolveUiAiConfig(cfg);
  if (!conf || !conf.uiAiFallback || conf.uiAiVerify === false) return true;
  for (let i = 0; i < Math.max(1, attempts); i++) {
    const r = await aiUiObserve(page, conf, { expectation: "joined" }, onEvent);
    if (!r.checked || r.ok) return true;
    if (i + 1 < attempts) await page.waitForTimeout(2000);
  }
  return false;
}

// Выполнить AI-fallback для конкретной цели. verify() проверяет, что действие
// реально привело к нужному состоянию; без verify успешный клик считается
// выполненным (вызывающий код всё равно переклассифицирует страницу сам).
export async function aiUiFallback(page, cfg, opts, onEvent = () => {}, verify = null) {
  const conf = await resolveUiAiConfig(cfg);
  if (!conf || !conf.uiAiFallback) return false;
  const attempts = conf.uiAiMaxAttempts ?? 2;
  if (!(attempts > 0)) return false;
  const { scene, goal, value = null } = opts || {};
  if (!GOAL_ALLOW[goal]) return false;
  let allOk = false;
  try {
    for (let attempt = 1; attempt <= attempts; attempt++) {
      await clearMarks(page);
      const cands = await collectCandidates(page);
      if (!cands.length) return false;
      // Нет ни одного кандидата, подходящего под цель/white-list: не тратим
      // скриншоты и запрос к модели (и не показываем приватный экран зря).
      if (!cands.some((c) => goalAllows(goal, c))) return false;
      const images = conf.uiAiVision
        ? await captureUiImages(page, cands, goal, conf.uiAiMaxImages ?? 4)
        : [];
      const clickCands = cands;
      const decision = await requestDecision(
        conf, scene, goal, clickCands, images, value);
      const check = validateDecision(decision, clickCands, goal, value);
      if (!check.ok) {
        onEvent("ai_ui_action",
          `AI-fallback ${goal}: отклонено (${check.reason})` +
          (decision?.reason ? ` — ${String(decision.reason).slice(0, 120)}` : ""));
        if (!decision) return false;
        continue;
      }
      const act = check.decision;
      if (act.action === "none") {
        onEvent("ai_ui_action",
          `AI-fallback ${goal}: модель выбрала none` +
          (decision?.reason ? ` (${String(decision.reason).slice(0, 120)})` : ""));
        return false;
      }
      const fillVal = act.action === "fill" ? String(act.value || "") : "";
      const ok = act.action === "click"
        ? await clickCandidate(page, act.candidate)
        : await fillCandidate(page, act.candidate, fillVal);
      allOk = ok;
      onEvent("ai_ui_action",
        `AI-fallback ${goal}: ${act.action} #${act.candidate.id} ` +
        `«${normalizeLabel(act.candidate.label || act.candidate.text)}»` +
        (decision?.confidence != null
          ? ` (conf=${Number(decision.confidence).toFixed(2)})` : "") +
        (ok ? "" : " — действие не выполнено"));
      if (!ok) continue;
      await page.waitForTimeout(1200);
      if (!verify) return true;
      if (await verify()) return true;
    }
    return allOk && !verify;
  } catch {
    return false;
  } finally {
    await clearMarks(page);
  }
}
