// Редакт URL для диагностики: убираем query/hash, чтобы pwd из ссылки входа
// не попадал в Job.error / журнал / письма.
export function redactUrl(value) {
  const raw = String(value ?? "");
  try {
    const u = new URL(raw);
    return (u.origin + u.pathname).slice(0, 80);
  } catch {
    return raw.split(/[?#]/, 1)[0].slice(0, 80);
  }
}

// Редакция pwd/passcode в произвольном тексте: сообщения об ошибках
// Playwright (page.goto и др.) содержат полный URL входной ссылки в call log.
// Значение параметра меняем на <redacted>, сам URL и остальной текст
// остаются для диагностики.
const PWD_RE = /([?&](?:pwd|passcode)=)[^&#\s"'`<>()\]]+/gi;
export function redactText(value) {
  return String(value ?? "").replace(PWD_RE, "$1<redacted>");
}
