"""Интеграция с порталом планёрок (portal.example.ru/meetings).

Внешний сервис дергает нас при создании/изменении/удалении совещаний,
запланированных в одной из трёх Zoom-комнат:

    "Room Gold"   -> пресет "Gold"
    "Room Silver" -> пресет "Silver"
    "Room Vip"    -> пресет "VIP"

Ссылка и пароль комнаты берутся из PresetLink (пароль — в secrets store).
При изменении/удалении встреча ищется по названию (опционально — за дату,
локальный пояс) среди встреч, созданных интеграцией (created_by='planer').
Наивные datetime из портала = локальное время (МСК), как в web-формах.
"""
from __future__ import annotations

import datetime as dt
import threading

from sqlalchemy import select

from .db import get_session
from .jobs_api import _KEEP, cancel_job, create_job, update_job
from .models import Job
from .presets_api import get_preset_join, list_presets
from .tz import local_to_utc

# нормализованное название комнаты портала -> заголовок пресета ссылки Zoom
ROOM_PRESETS = {
    "Room gold": "Gold",
    "Room silver": "Silver",
    "Room vip": "VIP",
}

CREATED_BY = "planer"

# статусы, среди которых ищем «ту самую» встречу при изменении (терминальные
# done/failed — мимо; cancelled остаётся, чтобы повторный PATCH дал 422, а не 404)
SEARCH_STATUSES = ("scheduled", "launching", "recording", "uploading", "cancelled")

# статусы, из которых встреча ещё отменяема (совпадает с тем, что умеет
# jobs_api.cancel_job; отмена из done/failed — 409)
CANCEL_STATUSES = ("scheduled", "launching", "recording", "uploading")

# статусы живой встречи, на которые действует дедупликация POST (ретрай портала
# может прийти уже после того, как планировщик поднял запуск)
ACTIVE_STATUSES = ("scheduled", "launching", "recording")

_create_lock = threading.Lock()  # api — один процесс (uvicorn): SELECT dedupa +
                                 # INSERT vstrechi serialize vnutri nego


class PlanerError(Exception):
    """Ошибка интеграции с HTTP-кодом для REST-слоя."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def _norm(value: str | None) -> str:
    return " ".join((value or "").strip().lower().split())


def _preset_for_room(room: str) -> str:
    """Заголовок пресета для комнаты портала; PlanerError если комната неизвестна."""
    preset = ROOM_PRESETS.get(_norm(room))
    if preset is None:
        raise PlanerError(
            f"Неизвестная комната: {room!r}. "
            f"Допустимы: Room Gold, Room Silver, Room Vip", 400)
    return preset


def missing_room_presets() -> list[str]:
    """Заголовки пресетов комнат портала, для которых нет ссылки в preset_links.

    Пресеты Gold/Silver/VIP — данные на сервере (не миграция): без них POST
    для комнаты отдаёт 409, и интеграция молча деградирует.
    """
    titles = {_norm(p.title) for p in list_presets()}
    return [t for t in dict.fromkeys(ROOM_PRESETS.values()) if _norm(t) not in titles]


def _room_join_info(room: str) -> tuple[str, str | None]:
    """(meeting_link, pwd) комнаты из пресета; 409 если пресет не настроен."""
    preset_title = _preset_for_room(room)
    for p in list_presets():
        if _norm(p.title) == _norm(preset_title):
            join = get_preset_join(p.id)
            if join is None or not join[0]:
                break
            return join
    raise PlanerError(
        f"Комната {room!r} не настроена: нет пресета ссылки «{preset_title}»", 409)


def _msk(value: dt.datetime | None) -> dt.datetime | None:
    if value is not None:
        return local_to_utc(value)  # наивное = МСК, aware — как прислали
    return None


def _find_single(*, title: str, date: dt.date | None,
                 statuses: tuple[str, ...]) -> Job:
    """Единственная встреча интеграции по названию (и, если задана, дате МСК)."""
    topic = (title or "").strip()
    if not topic:
        raise PlanerError("Название встречи не может быть пустым", 422)
    conds = [Job.topic == topic, Job.created_by == CREATED_BY,
             Job.status.in_(statuses)]
    if date is not None:
        # фильтр по дате — SQL-диапазон по start_at (сутки локального пояса):
        # limit(10) — только страховка неоднозначности, он не должен отсекать
        # кандидатов раньше фильтрации
        day_start = local_to_utc(dt.datetime.combine(date, dt.time.min))
        day_end = local_to_utc(dt.datetime.combine(
            date + dt.timedelta(days=1), dt.time.min))
        conds.append(Job.start_at >= day_start)
        conds.append(Job.start_at < day_end)
    with get_session() as s:
        jobs = s.scalars(
            select(Job).where(*conds)
            .order_by(Job.start_at.desc()).limit(10)
        ).all()
    if not jobs:
        raise PlanerError(f"Встреча «{topic}» не найдена", 404)
    if len(jobs) > 1:
        ids = ", ".join(str(j.id) for j in jobs)
        raise PlanerError(
            f"Найдено несколько встреч «{topic}» (id: {ids}) — "
            "уточните датой или job_id", 409)
    return jobs[0]


def _resolve(*, title: str, date: dt.date | None, job_id: int | None,
             statuses: tuple[str, ...]) -> Job:
    """Встреча интеграции по job_id либо по title (+date), только created_by=planer."""
    if job_id is not None:
        with get_session() as s:
            job = s.get(Job, job_id)
        if job is None or job.created_by != CREATED_BY:
            raise PlanerError(f"Встреча #{job_id} не найдена", 404)
        return job
    return _find_single(title=title, date=date, statuses=statuses)


def create_meeting(*, room: str, title: str,
                   start_at: dt.datetime,
                   end_at: dt.datetime | None = None) -> tuple[Job, bool]:
    """Создать встречу в комнате портала. Возвращает (job, deduplicated).

    Повторный вызов с тем же названием и временем (retry портала после
    сетевого таймаута) возвращает уже созданную встречу, а не дубликат —
    в т.ч. если встреча уже в запуске/записи (ACTIVE_STATUSES).
    """
    topic = (title or "").strip()[:512]
    if not topic:
        raise PlanerError("Название встречи не может быть пустым", 422)
    link, pwd = _room_join_info(room)
    start_utc, end_utc = _msk(start_at), _msk(end_at)
    # SELECT dedupa + INSERT pod odnim lokom: parallel'nyye retry portala ne
    # dolzhny proyti proverku dedupa odnovremenno i sozdat' dvukh bliznetsov
    with _create_lock:
        with get_session() as s:
            dup = s.scalars(select(Job).where(
                Job.topic == topic, Job.created_by == CREATED_BY,
                Job.status.in_(ACTIVE_STATUSES),
                Job.start_at == start_utc).limit(1)).first()
            if dup is not None:
                return dup, True
        try:
            job = create_job(meeting_link=link, pwd=pwd, topic=topic,
                             start_at=start_utc, end_at=end_utc,
                             created_by=CREATED_BY)
        except ValueError as e:
            raise PlanerError(str(e), 422)
    return job, False


def update_meeting(*, title: str, start_at: dt.datetime,
                   end_at: dt.datetime | None = None,
                   new_title: str | None = None,
                   date: dt.date | None = None,
                   job_id: int | None = None) -> Job:
    """Изменить ещё не начатую встречу интеграции.

    Поиск — по job_id либо по title (+date). Пустой end_at = не менять.
    Найденная запущенная встреча (не scheduled) -> 422, а не 404.
    """
    job = _resolve(title=title, date=date, job_id=job_id,
                   statuses=SEARCH_STATUSES)
    topic = ((new_title if new_title and new_title.strip() else title)
             or "").strip()[:512]
    try:
        return update_job(job.id, topic=topic,
                          start_at=_msk(start_at),
                          end_at=_msk(end_at) if end_at is not None else _KEEP)
    except KeyError:
        raise PlanerError(f"Встреча #{job.id} не найдена", 404)
    except ValueError as e:
        raise PlanerError(str(e), 422)


def cancel_meeting(*, title: str, date: dt.date | None = None,
                   job_id: int | None = None) -> tuple[Job, bool]:
    """Отменить встречу интеграции. Возвращает (job, already_cancelled).

    Повторная отмена (retry портала) идемпотентна: уже cancelled -> already.
    Одинакова для поиска по title и по job_id (CANCEL_STATUSES — единый набор).
    """
    if job_id is not None:
        with get_session() as s:
            job = s.get(Job, job_id)
        if job is None or job.created_by != CREATED_BY:
            raise PlanerError(f"Встреча #{job_id} не найдена", 404)
        if job.status == "cancelled":
            return job, True
    else:
        job = _find_single(title=title, date=date,
                           statuses=CANCEL_STATUSES + ("cancelled",))
    if job.status == "cancelled":
        return job, True
    if job.status not in CANCEL_STATUSES:
        raise PlanerError(
            f"Встречу #{job.id} в статусе «{job.status}» отменить нельзя", 409)
    cancelled = cancel_job(job.id)
    if cancelled is None:
        raise PlanerError(f"Встреча #{job.id} не найдена", 404)
    return cancelled, False
