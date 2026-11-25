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
