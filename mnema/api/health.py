"""/health (без синхронных probe) и /api/capabilities (свежие пробы)."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ..core.capabilities import capability_status
from ..core.db import get_session
from ..core.models import SessionHealth
from ..core.queue import redis_url
from .common import token_ok

router = APIRouter()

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
    session_ok = None
    with get_session() as s:
        h = s.scalars(select(SessionHealth).order_by(SessionHealth.checked_ts.desc())).first()
        if h:
            session_ok = {"ok": h.ok, "detail": h.detail, "checked_ts": h.checked_ts}
    queue_ok = None
    try:
        from redis import Redis
        from ..core.queue import redis_url
        R = Redis.from_url(redis_url(), socket_connect_timeout=1)
        R.ping()
        queue_ok = True
    except Exception:
        queue_ok = False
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
