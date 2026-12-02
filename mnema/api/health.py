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
from .common import token_ok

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
        Redis.from_url(redis_url(), socket_connect_timeout=1).ping()
        queue_ok = True
    except Exception:
        queue_ok = False
    with _health_lock:
        _health_cache.update(engine=engine, ts=time.monotonic(),
                             queue=queue_ok, session=session_ok)
    return queue_ok, session_ok

@router.get("/health")
def health(request: Request):
    """P2-5: раньше всегда возвращал 200/"ok", даже когда redis лежал и
    очередь мертва — дефект был невидим мониторингу. Теперь при queue_ok=false
    — 503 "degraded" (compose-healthcheck и мониторинг видят). Возможности
    (llm/asr/mail) в status не входят: они capability, не зависимость запуска.
    Аудит 12.2026: capabilities БЕЗ синхронных probe (2×5 с на каждый
    healthcheck-интервал 30 с → api уходил в unhealthy при живой БД);
    свежий probe — GET /api/capabilities.
    Аудит 12.2026 (периметр): при заданном API_TOKEN анонимный запрос получает
    только status/queue (healthcheck compose не знает токен); capabilities и
    состояние Zoom-сессии — по токену."""
    full = token_ok(request)
    caps = capability_status(probe=False)
    queue_ok, session_ok = _cached_dependencies()
    llm = caps["llm"]
    asr = caps["asr"]
    mail = caps["mail"]
    degraded = not queue_ok
    payload = {
        "status": "degraded" if degraded else "ok",
        "capabilities": {
            "llm": llm, "asr": asr, "mail": mail,
        },
        "zoom_session": session_ok,
        "queue": queue_ok,
    }
    if degraded:
        return JSONResponse(payload if full else
                            {"status": payload["status"], "queue": queue_ok},
                            status_code=503)
    if not full:
        return {"status": payload["status"], "queue": queue_ok}
    return payload


@router.get("/api/capabilities")
def api_capabilities(force: bool = False):
    """Свежие capability-пробы LLM/ASR (синхронно, до 2×5 с): ручной вызов
    оператором/мониторингом; /health их не выполняет."""
    return capability_status(force=force)
