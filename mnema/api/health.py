"""/health (без синхронных probe) и /api/capabilities (свежие пробы)."""
from __future__ import annotations

import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ..core.capabilities import capability_status
from ..core.db import get_engine, get_session
from ..core.models import SessionHealth
from ..core.queue import redis_url
from .common import authenticated

router = APIRouter()

_HEALTH_TTL_S = 5.0
_health_cache: dict = {"engine": None, "ts": 0.0, "queue": False,
                       "session": None}
_health_lock = threading.Lock()


def _cached_dependencies() -> tuple[bool, dict | None]:
    """SessionHealth + Redis ping с коротким TTL: /health дергается compose
    каждые 30 с, но и мониторинг/UI могут чаще. Ошибка не живёт дольше TTL."""
    engine = get_engine()
    now = time.monotonic()
    with _health_lock:
        if _health_cache["engine"] is engine \
                and now - _health_cache["ts"] < _HEALTH_TTL_S:
            return _health_cache["queue"], _health_cache["session"]
    session_ok = None
    with get_session() as s:
        h = s.scalars(select(SessionHealth).order_by(
            SessionHealth.checked_ts.desc())).first()
        if h:
            session_ok = {"ok": h.ok, "detail": h.detail,
                          "checked_ts": h.checked_ts}
    try:
        from redis import Redis
        # socket_timeout: redis, принявший TCP но молчащий (полумёртвый),
        # блокировал ping навсегда — healthcheck копил threadpool-слоты
        # (аудит 12.2026)
        Redis.from_url(redis_url(), socket_connect_timeout=1,
                       socket_timeout=1).ping()
        queue_ok = True
    except Exception:
        queue_ok = False
    with _health_lock:
        _health_cache.update(engine=engine, ts=time.monotonic(),
                             queue=queue_ok, session=session_ok)
    return queue_ok, session_ok

def snapshot() -> dict:
    """Снимок состояния для /health и HTML-страницы /status: без синхронных
    probe внешних сервисов (LLM/ASR), с кэшированными пробами БД/Redis."""
    caps = capability_status(probe=False)
    queue_ok, session_ok = _cached_dependencies()
    return {
        "status": "degraded" if not queue_ok else "ok",
        "capabilities": {
            "llm": caps["llm"], "asr": caps["asr"], "mail": caps["mail"],
            "links": caps["links"], "export": caps["export"],
        },
        "zoom_session": session_ok,
        "queue": queue_ok,
    }


@router.get("/health")
def health(request: Request):
    """P2-5: раньше всегда возвращал 200/"ok", даже когда redis лежал и
    очередь мертва — дефект был невидим мониторингу. Теперь при queue_ok=false
    — 503 "degraded" (compose-healthcheck и мониторинг видят). Возможности
    (llm/asr/mail) в status не входят: они capability, не зависимость запуска.
    Аудит 12.2026: capabilities БЕЗ синхронных probe (2×5 с на каждый
    healthcheck-интервал 30 с → api уходил в unhealthy при живой БД);
    свежий probe — GET /api/capabilities.
    Аудит 12.2026 (периметр): при включённой авторизации анонимный запрос
    получает только status/queue (healthcheck compose не знает токен);
    capabilities и состояние Zoom-сессии — только аутентифицированному
    (машина-ключ или вошедший пользователь)."""
    full = authenticated(request)
    payload = snapshot()
    degraded = not payload["queue"]
    if degraded:
        return JSONResponse(payload if full else
                            {"status": payload["status"],
                             "queue": payload["queue"]},
                            status_code=503)
    if not full:
        return {"status": payload["status"], "queue": payload["queue"]}
    return payload


_CAPS_FORCE_MIN_INTERVAL_S = 15.0
_caps_force_lock = threading.Lock()
_caps_last_force_ts = [0.0]


@router.get("/api/capabilities")
def api_capabilities(force: bool = False):
    """Свежие capability-пробы LLM/ASR (синхронно, до 2×5 с): ручной вызов
    оператором/мониторингом; /health их не выполняет.

    Аудит 12.2026: force не должен выедать threadpool повторными пробами —
    между успешными force-пробами пауза _CAPS_FORCE_MIN_INTERVAL_S, частые
    вызовы получают закэшированное состояние без новой сетевой пробы."""
    if force:
        with _caps_force_lock:
            now = time.monotonic()
            if now - _caps_last_force_ts[0] < _CAPS_FORCE_MIN_INTERVAL_S:
                force = False  # throttle: вместо синхронной пробы — кеш
            else:
                _caps_last_force_ts[0] = now
    return capability_status(force=force)


@router.get("/api/session/health")
def api_session_health():
    """Последняя проверка Zoom-сессии. Сначала переносит свежий результат
    web-bot из redis, чтобы дашборд не ждал maintenance-тик."""
    from ..core.session_health import drain_results, latest, to_iso
    drain_results()
    h = latest()
    if h is None:
        return {"ok": None, "detail": None, "checked_ts": None}
    return {"ok": h.ok, "detail": h.detail,
            "checked_ts": to_iso(h.checked_ts)}


@router.post("/api/session/check")
def api_session_check():
    """Поставить health-check Zoom-сессии в очередь web-bot (ручная кнопка).

    `queued=false` — web-bot/redis недоступны; `since` — время последней
    проверки, по нему дашборд отличает новый результат от старого."""
    from ..core.jobs_launch import request_session_healthcheck
    from ..core.session_health import latest, to_iso
    queued = request_session_healthcheck()
    h = latest()
    return {"ok": True, "queued": bool(queued),
            "since": to_iso(h.checked_ts) if h is not None else None}
