// Общий cooldown алертов, изолированный по ключу (job_id).
export function cooldownAllowed(store, key, cooldownMs, now = Date.now()) {
  if (store.has(key) && now - store.get(key) < cooldownMs) return false;
  store.set(key, now);
  return true;
}
