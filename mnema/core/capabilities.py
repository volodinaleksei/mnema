"""Состояние capabilities (FT-39): computed + лёгкий health-probe с cooldown.

not_configured: URL пуст; configured: URL задан;
misconfigured: URL задан, но probe не отвечает.
probe: GET /models (llm), GET /models или /health (asr) — дёшево.

P2-2: links — доступность ссылок в письмах (confirm-end/протоколы); дефолтный
localhost при настроенном SMTP даёт misconfigured (дефолт не меняем).
"""
from __future__ import annotations

import datetime as dt
import threading
import time

import httpx

from . import settings
from .registry import state_for

_cooldowns: dict[str, tuple[float, dict]] = {}
PROBE_COOLDOWN_S = 30

# Аудит 12.2026: export_state ходит stat'ами в EXPORT_DIR (CIFS-маунт) на
# КАЖДЫЙ вызов capability_status(probe=False) — то есть на каждый /health.
# Зависший hard-mount SMB вешал бы healthcheck и уронил api в unhealthy при
# живом API. Кэш 5 с (как у зависимостей /health) + единственный
# одновременный refresh: зависший refresh не плодит потоки, остальные
# запросы отдают последнее известное состояние.
_EXPORT_STATE_TTL_S = 5.0
# Сколько ждём refresh в запросе: дольше — отдаём pending, не вешая /health
# на зависшем CIFS hard-mount. Первый refresh идёт в фоновом потоке, чтобы
# даже холодный кэш не блокировал healthcheck бесконечно.
_EXPORT_STATE_WAIT_S = 1.0
_export_state_cache: dict = {"key": None, "ts": 0.0, "state": None}
_export_state_lock = threading.Lock()
_export_refresh_lock = threading.Lock()


def _reset_export_state_cache() -> None:
    """Сброс кэша (для тестов)."""
    with _export_state_lock:
        _export_state_cache.update(key=None, ts=0.0, state=None)


def _pending_export_state() -> dict:
    """Ответ, пока первая/очередная проверка ещё не завершилась (не блокирует
    /health файловыми stat'ами по зависшему CIFS)."""
    return {"state": "pending", "path": None, "marker": False,
            "detail": "проверка выгрузки ещё выполняется"}

# P2-2: адреса, которые откроются только на самом сервере.
_LOCAL_URL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "::"}
PUBLIC_URL_MISCONFIGURED_DETAIL = (
    "MNEMA_PUBLIC_URL указывает на локальный адрес — ссылки confirm-end и на "
    "протоколы в письмах откроются только на сервере; задайте внешний URL")


def _url_host(url: str) -> str | None:
    from urllib.parse import urlsplit
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return (host or "").lower() or None


def public_links_state(public_url: str | None = None,
                       smtp_host: str | None = None) -> dict:
    """P2-2: состояние ссылок в письмах (confirm-end, протоколы).

    SMTP не настроен -> письма не уходят, состояние not_configured.
    SMTP настроен, а MNEMA_PUBLIC_URL пуст/дефолтный localhost (или иной
    loopback) -> misconfigured: оператор снаружи не откроет ссылку, хотя
    запись и письмо продолжаются — дефект иначе невидим.
    Дефолт MNEMA_PUBLIC_URL не меняем: локальная разработка работает как
    раньше, это только диагностика.
    """
    url = (settings.get("MNEMA_PUBLIC_URL", "") if public_url is None
           else public_url).strip()
    smtp = (settings.get("SMTP_HOST", "") if smtp_host is None
            else smtp_host).strip()
    effective_url = url or "http://localhost:8000"
    host = _url_host(effective_url)
    out = {"state": "not_configured", "url": effective_url, "host": host,
           "detail": "SMTP не настроен — письма не отправляются"}
    if not smtp:
        return out
    if host is None or host in _LOCAL_URL_HOSTS:
        out["state"] = "misconfigured"
        out["detail"] = PUBLIC_URL_MISCONFIGURED_DETAIL
        return out
    out["state"] = "configured"
    out["detail"] = None
    return out


def export_state(force: bool = False) -> dict:
    """Состояние выгрузки в SMB-шару и retention-предохранителя (P1-1).

    not_configured: EXPORT_DIR не задан — выгрузка выключена, retention
    работает по возрасту без ожидания шары.
    configured: каталог доступен на запись и подтверждён маркером
    `.mnema-export` — retention удаляет исходники только после выгрузки.
    misconfigured: EXPORT_DIR задан, но каталог недоступен/не writable или
    маркера нет — retention приостановлен (fail-closed), оператор получает
    alert. Именно это состояние не было видно в панели.

    Результат кэшируется на _EXPORT_STATE_TTL_S (ключ — EXPORT_DIR): fs-stat
    по живому CIFS занимает мс, по зависшему — вечно; см. комментарий к кэшу
    выше. force=True — проверить заново."""
    key = settings.get("EXPORT_DIR", "")
    now = time.monotonic()
    with _export_state_lock:
        if (not force and _export_state_cache["key"] == key
                and _export_state_cache["state"] is not None
                and now - _export_state_cache["ts"] < _EXPORT_STATE_TTL_S):
            return dict(_export_state_cache["state"])
    if not _export_refresh_lock.acquire(blocking=False):
        # refresh уже выполняется (возможно, завис на SMB) — не ждём его и
        # не плодим зависшие потоки: отдаём последнее известное состояние,
        # а на холодном кэше — pending (без нового FS-вызова).
        with _export_state_lock:
            if (_export_state_cache["state"] is not None
                    and _export_state_cache["key"] == key):
                return dict(_export_state_cache["state"])
        return _pending_export_state()

    done = threading.Event()

    def _refresh() -> None:
        try:
            state = _export_state_uncached()
            with _export_state_lock:
                _export_state_cache.update(key=key, ts=time.monotonic(),
                                           state=state)
        except Exception as e:  # noqa: BLE001 — диагностика не роняет /health
            with _export_state_lock:
                if _export_state_cache["state"] is None:
                    _export_state_cache.update(
                        key=key, ts=time.monotonic(),
                        state={"state": "misconfigured", "path": None,
                               "marker": False,
                               "detail": "проверка выгрузки не удалась: "
                                         f"{type(e).__name__}"})
        finally:
            _export_refresh_lock.release()
            done.set()

    try:
        threading.Thread(target=_refresh, name="export-state-refresh",
                         daemon=True).start()
    except Exception:  # noqa: BLE001 — нет потоков: не блокируем запрос
        _export_refresh_lock.release()
        return _pending_export_state()

    if not done.wait(_EXPORT_STATE_WAIT_S):
        # Зависший refresh (CIFS) не должен вешать запрос: отдаём последнее
        # известное состояние или pending; поток сам обновит кэш, когда ответит.
        with _export_state_lock:
            state = _export_state_cache["state"]
            if state is not None and _export_state_cache["key"] == key:
                return dict(state)
        return _pending_export_state()
    with _export_state_lock:
        state = _export_state_cache["state"]
        if state is not None and _export_state_cache["key"] == key:
            return dict(state)
    return _pending_export_state()


def _export_state_uncached() -> dict:
    try:
        from .export import (EXPORT_MARKER, export_configured, export_dir,
                             export_target_safe)
        d = export_dir()
        if d is None:
            return {"state": "not_configured", "path": None, "marker": False,
                    "detail": "EXPORT_DIR не задан — выгрузка в шару выключена"}
        marker = (d / EXPORT_MARKER).is_file()
        out = {"state": "misconfigured", "path": str(d), "marker": marker}
        if not export_configured():
            out["detail"] = ("каталог выгрузки недоступен или не доступен "
                             "на запись")
            return out
        if not export_target_safe():
            out["detail"] = ("нет маркера .mnema-export — retention "
                             "приостановлен, старые записи не удаляются")
            return out
        out["state"] = "configured"
        out["detail"] = None
        return out
    except Exception as e:  # noqa: BLE001 — диагностика не должна ронять /health
        return {"state": "misconfigured", "path": None, "marker": False,
                "detail": f"проверка выгрузки не удалась: {type(e).__name__}"}


def _probe(base_url: str, api_key: str | None, probe_path: str = "/models") -> tuple[bool, str]:
    url = base_url.rstrip("/") + probe_path
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = httpx.get(url, headers=headers, timeout=5.0)
        if 200 <= r.status_code < 400:
            return True, f"HTTP {r.status_code}"
        return False, f"HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__


def capability_status(force: bool = False, probe: bool = True) -> dict:
    """probe=False — без сети (аудит 12.2026): /health и дашборд не должны
    синхронно ходить в LLM/ASR (probe 2×5 s на каждый healthcheck → api
    уходил в unhealthy при живой БД и очереди). Состояние при этом
    computed из env/UI, а если probe уже делался — показываем последний
    результат из кэша. Свежий probe — через /api/capabilities или force."""
    out: dict[str, dict] = {}
    for cap in ("llm", "asr", "mail"):
        base = state_for(cap)
        if cap == "mail":
            # IMAP-опрос не дёргаем из /health: состояние computed из env/UI,
            # результат последней проверки — в mail_sync.status()/journal.
            out[cap] = base
            continue
        if cap == "llm":
            url = settings.get("LLM_BASE_URL", "").strip()
            key = settings.get("LLM_API_KEY", "").strip()
        else:
            url = settings.get("ASR_BASE_URL", "").strip()
            key = settings.get("ASR_API_KEY", "").strip()
        if base["state"] == "configured" and url:
            probe_path = "/models" if cap == "llm" else "/v1/models"
            now = time.monotonic()
            last = _cooldowns.get(cap)
            if last is not None:
                # прошлый результат живёт, пока не истёк cooldown
                base["probe"] = last[1].get("probe")
                base["state"] = last[1]["state"]
            if probe and (force or last is None
                          or (now - last[0]) > PROBE_COOLDOWN_S):
                ok, detail = _probe(url, key, probe_path)
                base["probe"] = {
                    "ok": ok, "detail": detail,
                    "checked_ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
                base["state"] = "configured" if ok else "misconfigured"
                _cooldowns[cap] = (now, dict(base))
            out[cap] = base
            continue
        out[cap] = base
    out["links"] = public_links_state()
    out["export"] = export_state(force=force)
    return out
