"""Почта: статус, проверка подключения, ручной опрос (расписание из ICS)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

router = APIRouter()

@router.get("/api/mail/status")
def api_mail_status():
    from ..core.mail_sync import status as mail_status
    return mail_status()


@router.post("/api/mail/test")
def api_mail_test():
    from ..core.mail_sync import test_connection
    return test_connection()


@router.post("/api/mail/poll")
def api_mail_poll():
    from ..core.mail_sync import poll_once
    result = poll_once(force=True)
    if not result.get("configured", True):
        raise HTTPException(409, result.get("error") or "почта не настроена")
    if result.get("busy"):
        raise HTTPException(409, result.get("error") or "проверка уже идёт")
    return result
