import { buildJoinUrl } from "./config.js";

// Ссылка входа из join-info: прямая invite-ссылка (PMN /my/..., /j/...)
// с паролем либо шаблон. Защита от старых записей с чистым номером в
// join_link: голый ID — не URL, page.goto его не откроет.
export function joinUrlFromMeta(cfg, meta) {
  if (meta.join_link && /^https?:\/\//i.test(String(meta.join_link))) {
    let u = meta.join_link;
    if (meta.pwd && !/[?&](?:pwd|passcode)=/.test(u)) {
      u += (u.includes("?") ? "&" : "?") + "pwd=" + encodeURIComponent(meta.pwd);
    }
    return u;
  }
  return buildJoinUrl(cfg, meta.meeting_id, meta.pwd);
}

// Роль текстового поля на экране pre-join по его атрибутам. Zoom не даёт
// стабильных id, поэтому смотрим name/id/placeholder/aria-label. Раньше
// бот заполнял первый input[type=text] именем — на экране «введите код
// доступа» это был passcode, и Join отправлял неверный пароль.
export function classifyTextInput(attrs = {}) {
  const text = [attrs.name, attrs.id, attrs.placeholder, attrs.ariaLabel]
    .filter(Boolean).join(" ").toLowerCase();
  if (String(attrs.type || "").toLowerCase() === "password"
      || /passcode|password|\bpwd\b|код\s*доступа|пароль/.test(text)) {
    return "passcode";
  }
  if (/name|имя/.test(text)) return "name";
  return "other";
}
