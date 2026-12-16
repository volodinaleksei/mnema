"""noVNC-роуты: setup-сессия и индивидуальные экраны встреч."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ..core.db import get_session
from ..core.models import Job, SessionEvent
from ..core import vnc as vnc_svc
from .common import VNC_LIVE_STATUSES, vnc_payload as _vnc_payload

router = APIRouter()

@router.get("/api/vnc/sessions")
def api_vnc_sessions():
    """Состояние всех VNC-сессий (setup + job-<id>) — для UI и диагностики."""
    return vnc_svc.read_sessions()


@router.post("/api/vnc/setup/open")
def api_vnc_setup_open(request: Request):
    """Сессия настройки: открыть/поднять живой браузер с Zoom для въезда
    оператора (печеньки и отпечатки базы). Возвращает ссылку на noVNC."""
    queued = vnc_svc.request_setup_open()
    s = vnc_svc.get_setup()
    return {"ok": True, "queued": queued, "session": s, "url": _vnc_payload(request, s)}


@router.post("/api/vnc/setup/restart")
def api_vnc_setup_restart(request: Request):
    queued = vnc_svc.request_setup_restart()
    s = vnc_svc.get_setup()
    return {"ok": True, "queued": queued, "session": s, "url": _vnc_payload(request, s)}


@router.post("/api/jobs/{jid}/vnc")
def api_job_vnc(jid: int, request: Request):
    """Экран встречи: если VNC-сессия живая (ready/running) — сразу
    возвращает ссылку; иначе ставит команду создания и пишет событие.
    URL даётся только для живой сессии — на мёртвый пот UI не ведём."""
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        if job.source == "upload":
            raise HTTPException(409, "для архивной записи VNC не нужен")
        live = vnc_svc.get_for_job(jid)
        if not live or live.get("status") not in VNC_LIVE_STATUSES:
            s.add(SessionEvent(job_id=jid, event="vnc_requested",
                               detail="индивидуальный экран встречи"))
            s.commit()
    url = _vnc_payload(request, live)
    if url:
        return {"ok": True, "queued": False, "session": live, "url": url}
    queued = vnc_svc.request_open(jid)
    return JSONResponse({"ok": True, "queued": queued, "session": live,
                         "url": None}, status_code=202)


@router.delete("/api/jobs/{jid}/vnc")
def api_job_vnc_close(jid: int):
    # Согласовано с POST: несуществующая встреча — 404, а не тихий ok
    # (аудит 12.2026).
    with get_session() as s:
        if s.get(Job, jid) is None:
            raise HTTPException(404)
    queued = vnc_svc.request_close(jid)
    return {"ok": True, "queued": queued}
