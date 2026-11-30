// Redakt URL dlya diagnostiki: ubiraem query/hash, chtoby pwd iz ssylki vhoda
// ne popadal v Job.error / zhurnal / pis'ma.
export function redactUrl(value) {
  const raw = String(value ?? "");
  try {
    const u = new URL(raw);
    return (u.origin + u.pathname).slice(0, 80);
  } catch {
    return raw.split(/[?#]/, 1)[0].slice(0, 80);
  }
}

// Redaktsiya pwd/passcode v proizvol'nom tekste: soobshcheniya ob oshibkah
// Playwright (page.goto i dr.) soderzhat polnyy URL vhodnoy ssylki v call log.
// Znachenie parametra menyayem na <redacted>, sam URL i ostal'noy tekst
// ostayutsya dlya diagnostiki.
const PWD_RE = /([?&](?:pwd|passcode)=)[^&#\s"'`<>()\]]+/gi;
export function redactText(value) {
  return String(value ?? "").replace(PWD_RE, "$1<redacted>");
}
