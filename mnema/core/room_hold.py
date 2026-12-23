"""Удержание web-bot в комнате до следующей встречи того же Zoom-ID.

После планового end_at web-bot выходит по тишине. Если следующая встреча
той же комнаты уже назначена (или её запуск уже получил failed(room_busy)),
боту выгоднее остаться в комнате и записать её в ту же сессию — иначе
запуск следующей встречи мог быть уже погашен room_busy, а бот успевает
выйти раньше её фактического начала. Решение «держать ли» принимает
web-bot (см. web-bot/src/room_hold.js), здесь — выборка следующей встречи
для join-info.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import and_, or_, select

from . import settings
from .db import get_session
from .models import Job, SessionEvent

DEFAULT_GRACE_MIN = 15.0
DEFAULT_LOOKAHEAD_MIN = 30.0
PLANNED_FAIL_REASONS = ("room_busy", "launch_missed")


def _setting_min(name: str, default: float) -> float:
    try:
        value = float(settings.get(name, str(int(default))))
    except (TypeError, ValueError):
        value = default
    return max(0.0, value)


def room_hold_grace_min() -> float:
    """ROOM_HOLD_GRACE_MIN: окно после start_at, 0/мусор -> выключено/дефолт."""
    return _setting_min("ROOM_HOLD_GRACE_MIN", DEFAULT_GRACE_MIN)


def room_hold_lookahead_min() -> float:
    """ROOM_HOLD_LOOKAHEAD_MIN: на сколько вперёд смотрим следующую встречу."""
    return _setting_min("ROOM_HOLD_LOOKAHEAD_MIN", DEFAULT_LOOKAHEAD_MIN)


def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def next_room_meeting(job_id: int, now: dt.datetime | None = None) -> dict | None:
    """Ближайшая ожидаемая встреча того же zoom_meeting_id после job.

    Кандидаты: ещё не стартовавшие scheduled и уже погашенные room_busy /
    launch_missed (они будут переиспользованы split'ом). Берём start_at
    не раньше now - ROOM_HOLD_GRACE_MIN — чтобы не «удерживаться» из-за
    старой неудачной встречи — и позже start_at текущего job. Возвращает
    {"id", "start_at"} (start_at в UTC) или None.
    """
    grace_min = room_hold_grace_min()
    if grace_min <= 0:
        return None
    now = _as_utc(now) or dt.datetime.now(dt.timezone.utc)
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return None
        mid = (job.zoom_meeting_id or "").strip()
        if not mid:
            return None
        lower = now - dt.timedelta(minutes=grace_min)
        conds = [
            Job.zoom_meeting_id == mid,
            Job.id != job.id,
            Job.parent_job_id.is_(None),
            Job.source != "split",
            Job.start_at.is_not(None),
            Job.start_at >= lower,
            or_(Job.status == "scheduled",
                and_(Job.status == "failed",
                     Job.fail_reason.in_(PLANNED_FAIL_REASONS))),
        ]
        anchor = _as_utc(job.start_at)
        if anchor is not None:
            conds.append(Job.start_at > anchor)
        row = s.scalars(select(Job).where(*conds)
                        .order_by(Job.start_at, Job.id).limit(1)).first()
        if row is None:
            return None
        start = _as_utc(row.start_at)
        if start is None:
            return None
        return {"id": row.id, "start_at": start}


def relaunch_room_busy_after_finished(
        job_id: int, *, now: dt.datetime | None = None,
        end_reason: str | None = None) -> int | None:
    """Вернуть в расписание следующую встречу, погашенную room_busy.

    Вызывается после /finished, когда запись освободила комнату (в т.ч.
    ведущий нажал End meeting for all): следующая встреча той же комнаты
    могла уже получить failed(room_busy) на prejoin, пока бот был в старой.
    Берём ближайшую такую встречу в окне [now - grace, now + lookahead],
    переводим failed(room_busy) -> scheduled и сразу ставим запуск
    (schedule_job_for сам сделает immediate push, т.к. prejoin уже прошёл).
    """
    grace_min = room_hold_grace_min()
    if grace_min <= 0:
        return None
    lookahead_min = room_hold_lookahead_min()
    now = _as_utc(now) or dt.datetime.now(dt.timezone.utc)
    with get_session() as s:
        current = s.get(Job, job_id)
        if current is None:
            return None
        mid = (current.zoom_meeting_id or "").strip()
        if not mid:
            return None
        lower = now - dt.timedelta(minutes=grace_min)
        upper = now + dt.timedelta(minutes=lookahead_min)
        conds = [
            Job.zoom_meeting_id == mid,
            Job.id != current.id,
            Job.parent_job_id.is_(None),
            Job.source != "split",
            Job.status == "failed",
            Job.fail_reason == "room_busy",
            Job.start_at.is_not(None),
            Job.start_at >= lower,
            Job.start_at <= upper,
        ]
        anchor = _as_utc(current.start_at)
        if anchor is not None:
            conds.append(Job.start_at > anchor)
        row = s.scalars(select(Job).where(*conds)
                        .order_by(Job.start_at, Job.id).limit(1)).first()
        if row is None:
            return None
        cand_id = row.id
    from .pipeline import TransitionRace, transition
    try:
        transition(cand_id, "scheduled", event=None)
    except (TransitionRace, ValueError):
        return None
    reason = (end_reason or "finished")[:64]
    with get_session() as s:
        job = s.get(Job, cand_id)
        if job is not None and job.status == "scheduled":
            job.fail_reason = None
            job.error = None
            job.join_attempts = 0
            job.ended_ts = None
            s.add(SessionEvent(
                job_id=cand_id, event="room_busy_retry",
                detail=f"комната освободилась после встречи #{job_id} "
                       f"({reason}) — возврат в расписание"))
            s.commit()
    from .scheduler import schedule_job_for
    schedule_job_for(cand_id)
    return cand_id
