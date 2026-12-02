"""Интеграция с порталом планёрок (portal.example.ru/meetings)."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..core.planer_sync import PlanerError, cancel_meeting, create_meeting, update_meeting

router = APIRouter()

class PlanerMeetingIn(BaseModel):
    room: str                      # "Room Gold" | "Room Silver" | "Room Vip"
    title: str                     # название совещания
    start_at: dt.datetime          # наивное = MSK
    end_at: dt.datetime | None = None


class PlanerMeetingPatch(BaseModel):
    title: str                     # текущее название для поиска
    start_at: dt.datetime          # новое время начала (наивное = MSK)
    end_at: dt.datetime | None = None
    new_title: str | None = None   # при переименовании
    date: dt.date | None = None    # сузить поиск по date (MSK)
    job_id: int | None = None      # точная ссылка вместо поиска по названию


def _planer_payload(job) -> dict:
    return {"id": job.id, "topic": job.topic, "status": job.status,
            "start_at": job.start_at, "end_at": job.end_at}


async def planer_error_handler(_request: Request, exc: PlanerError):
    """Единый mapping ошибок интеграции в HTTP-код (формат как у HTTPException).
    Регистрируется в main через app.add_exception_handler (у APIRouter нет
    exception_handler-декоратора)."""
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)})


@router.post("/api/planer/meetings")
def api_planer_create(body: PlanerMeetingIn):
    job, dedup = create_meeting(room=body.room, title=body.title,
                                start_at=body.start_at, end_at=body.end_at)
    return {**_planer_payload(job), "deduplicated": dedup}


@router.patch("/api/planer/meetings")
def api_planer_update(body: PlanerMeetingPatch):
    job = update_meeting(title=body.title, start_at=body.start_at,
                         end_at=body.end_at, new_title=body.new_title,
                         date=body.date, job_id=body.job_id)
    return _planer_payload(job)


@router.delete("/api/planer/meetings")
def api_planer_delete(title: str, date: dt.date | None = None,
                      job_id: int | None = None):
    job, already = cancel_meeting(title=title, date=date, job_id=job_id)
    return {**_planer_payload(job), "already_cancelled": already}
