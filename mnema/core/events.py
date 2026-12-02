"""Единый помощник SessionEvent (аудит 12.2026).

`_event`/`_log_event` с записью `SessionEvent(job_id, event, detail[:N])`
были продублированы трижды (split.py, export.py, worker/tasks.py). Одна
семантика: detail обрезается до 1000 символов, запись коммитится сразу.
"""
from __future__ import annotations

from .db import get_session
from .models import SessionEvent


def log_event(job_id: int, event: str, detail: str) -> None:
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event=event, detail=detail[:1000]))
        s.commit()
