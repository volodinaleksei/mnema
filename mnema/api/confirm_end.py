"""Подтверждение завершения записи: одноразовые ссылки из письма."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import select

from ..core.db import get_session
from ..core.models import ConfirmEndRequest, Job, SessionEvent
from ..core.notify import NotifyService, safe_screenshot_path
from ..core.pipeline import confirm_end_is_expired
from ..core import vnc as vnc_svc
from .common import email_vnc_url as _email_vnc_url
from .common import templates, vnc_payload as _vnc_payload
from .media import safe_job_audio_path as _safe_job_audio_path

router = APIRouter()

class ConfirmEndIn(BaseModel):
    reason: str | None = None
    screenshot_path: str | None = None


@router.post("/api/jobs/{jid}/confirm-end")
def api_job_confirm_end(jid: int, body: ConfirmEndIn, request: Request):
    """web-bot не уверен, идёт ли звук после планового окончания встречи:
    вместо автовыхода — письмо оператору с кнопками «Завершить» (одноразовый
    токен) и «Посмотреть экран» (noVNC) + скриншот. Запись продолжается."""
    import secrets
    from ..core.models import ConfirmEndRequest
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        if job.status != "recording":
            raise HTTPException(409, f"не запись: {job.status}")
        prev = s.scalars(select(ConfirmEndRequest).where(
            ConfirmEndRequest.job_id == jid,
            ConfirmEndRequest.status == "pending")).first()
        if prev is not None:
            return {"ok": True, "request_id": prev.id, "already_pending": True}
        req = ConfirmEndRequest(
            job_id=jid, token=secrets.token_urlsafe(24),
            reason=(body.reason or "")[:255] or None,
            screenshot_path=safe_screenshot_path(body.screenshot_path))
        s.add(req)
        # в событие журнала уходит ТОТ же обрезанный reason: сырой body.reason
        # (до MAX_REQUEST_MB) раздувал журнал и ответы карточки (аудит 12.2026)
        s.add(SessionEvent(job_id=jid, event="confirm_end_requested",
                           detail=req.reason or "нужно подтверждение завершения"))
        s.commit()
        s.refresh(req)
        topic, token, rid = job.topic, req.token, req.id
        shot = req.screenshot_path
    ns = NotifyService()
    # в письме ссылка должна быть внешней (оператор открывает не из docker-сети):
    # host и схема берутся ТОЛЬКО из MNEMA_PUBLIC_URL, никогда из Host
    # запроса (подменяемого клиентом) — см. common.email_vnc_url
    vnc_url = _email_vnc_url(ns.base_url, vnc_svc.get_for_job(jid))
    ns.enqueue("confirm_end",
               f"[Mnema] Завершить запись? {topic or 'встреча без темы'}",
               f"Встреча: {topic or '(без темы)'}\n"
               f"Плановое время окончания прошло, звука не слышно: "
               f"{body.reason or 'детектор не подтверждает тишину'}.\n"
               f"Запись продолжается. Завершить: "
               f"{ns.base_url}/confirm-end/{token}\n"
               + (f"Экран совещания: {vnc_url}\n" if vnc_url else "")
               + f"Задача: {ns.base_url}/jobs/{jid}",
               dedup_key=f"confirm_end:{jid}:{rid}",
               data={"job_id": jid, "topic": topic,
                     "reason": body.reason or "",
                     "confirm_url": f"{ns.base_url}/confirm-end/{token}",
                     "vnc_url": vnc_url or "",
                     "job_url": f"{ns.base_url}/jobs/{jid}"},
               screenshot_path=shot)
    ns.dispatch_pending_async(limit=5)  # P2-9: SMTP вне HTTP
    return {"ok": True, "request_id": rid}


@router.get("/confirm-end/{token}", response_class=HTMLResponse)
def confirm_end_page(token: str, request: Request):
    """Ссылка из письма: GET только показывает подтверждение. Prefetch
    почтовыми сканерами не должен останавливать живую запись — stop
    делает отдельный POST по кнопке."""
    from ..core.models import ConfirmEndRequest

    def _page(title: str, text: str, tone: str = "ok",
              icon: str = "✓") -> HTMLResponse:
        return templates.TemplateResponse(
            request, "status_page.html",
            {"request": request, "title": title, "text": text,
             "tone": tone, "icon": icon})

    with get_session() as s:
        req = s.scalars(select(ConfirmEndRequest).where(
            ConfirmEndRequest.token == token)).first()
        if req is None:
            raise HTTPException(404, "Ссылка не найдена")
        job = s.get(Job, req.job_id)
        topic = job.topic if job else ""
        if req.status != "pending":
            return _page("Уже обработано",
                         f"Запрос по встрече «{topic}» уже обработан ранее.")
        if confirm_end_is_expired(req):
            req.status = "expired"
            req.responded_ts = dt.datetime.now(dt.timezone.utc)
            s.add(SessionEvent(job_id=req.job_id, event="confirm_end_expired",
                               detail="срок действия ссылки истёк"))
            s.commit()
            return _page("Срок действия ссылки истёк",
                         f"Запрос по встрече «{topic}» больше не действует.")
        if job is None or job.status != "recording":
            return _page("Запись уже не активна",
                         f"Встреча «{topic}» уже не записывается — "
                         "завершать нечего.", tone="warn", icon="⚠")
        return templates.TemplateResponse(
            request, "confirm_end_confirm.html",
            {"request": request, "token": token, "topic": topic,
             "reason": req.reason or ""})


@router.post("/confirm-end/{token}", response_class=HTMLResponse)
def confirm_end_submit(token: str, request: Request):
    """Кнопка «Завершить запись»: ставится stop web-bot (как ручное
    завершение в WEB), запись уходит в processing. Одноразово."""
    from ..core.jobs_launch import request_stop
    from ..core.models import ConfirmEndRequest

    def _page(title: str, text: str, tone: str = "ok",
              icon: str = "✓") -> HTMLResponse:
        return templates.TemplateResponse(
            request, "status_page.html",
            {"request": request, "title": title, "text": text,
             "tone": tone, "icon": icon})

    with get_session() as s:
        req = s.scalars(select(ConfirmEndRequest).where(
            ConfirmEndRequest.token == token)).first()
        if req is None:
            raise HTTPException(404, "Ссылка не найдена")
        job = s.get(Job, req.job_id)
        topic = job.topic if job else ""
        if req.status != "pending":
            return _page("Уже обработано",
                         f"Запрос по встрече «{topic}» уже обработан ранее.")
        if confirm_end_is_expired(req):
            req.status = "expired"
            req.responded_ts = dt.datetime.now(dt.timezone.utc)
            s.add(SessionEvent(job_id=req.job_id, event="confirm_end_expired",
                               detail="срок действия ссылки истёк"))
            s.commit()
            return _page("Срок действия ссылки истёк",
                         f"Запрос по встрече «{topic}» больше не действует.")
        was_jid, was_recording = req.job_id, job is not None and job.status == "recording"
        req.status = "confirmed"
        req.responded_ts = dt.datetime.now(dt.timezone.utc)
        s.add(SessionEvent(job_id=req.job_id, event="confirm_end_confirmed",
                           detail="завершение подтверждено по ссылке из письма"))
        s.commit()
    stop_queued = request_stop(was_jid, reason="manual_leave") if was_recording else False
    if stop_queued:
        return _page("Завершение подтверждено",
                     "Бот выходит из созвона, запись уходит в обработку.")
    if was_recording:
        return _page("Запрос подтверждён",
                     "Внимание: команда остановки не поставилась в очередь "
                     "(redis недоступен) — завершите запись кнопкой «Завершить» "
                     "в интерфейсе Mnema.", tone="warn", icon="⚠")
    return _page("Запрос подтверждён",
                 "Запись уже не активна — завершать нечего.", tone="warn", icon="⚠")
