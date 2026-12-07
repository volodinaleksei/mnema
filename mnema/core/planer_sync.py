"""Интеграция с порталом планёрок (portal.example.ru/meetings).

Внешний сервис дергает нас при создании/изменении/удалении совещаний,
запланированных в одной из трёх Zoom-комнат:

    "Room Gold"   -> пресет "Gold"
    "Room Silver" -> пресет "Silver"
    "Room Vip"    -> пресет "VIP"

Ссылка и пароль комнаты берутся из PresetLink (пароль — в secrets store).
Сопоставление «комната портала -> заголовок пресета» — внешний JSON-файл
(config/planer_rooms.json, путь — env PLANER_ROOMS_FILE); при отсутствии или
битом файле — встроенный дефолт. Правка файла подхватывается без рестарта
(кэш по mtime/size).
При изменении/удалении встреча ищется по названию (опционально — за дату,
локальный пояс) среди встреч, созданных интеграцией (created_by='planer').
Наивные datetime из портала = локальное время (МСК), как в web-формах.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
from pathlib import Path

from sqlalchemy import select

from .db import get_session
from .jobs_api import _KEEP, cancel_job, create_job, update_job
from .models import Job
from .presets_api import get_preset_join, list_presets
from .tz import local_to_utc

log = logging.getLogger("mnema.planer")

# нормализованное название комнаты портала -> заголовок пресета ссылки Zoom
# (fallback, когда внешний файл отсутствует/битый; основной источник — см. файл)
DEFAULT_ROOM_PRESETS = {
    # Портал присылает «Zoom Gold/Silver/Vip» в ICS LOCATION, а ручные
    # планёрки — «Room ...». Держим оба варианта, чтобы сопоставление комнат
    # не зависело от того, какой файл подложен на сервере.
    "Room Gold": "Gold",
    "Room Silver": "Silver",
    "Room Vip": "VIP",
    "Zoom Gold": "Gold",
    "Zoom Silver": "Silver",
    "Zoom Vip": "VIP",
}

# путь по умолчанию: <корень репо>/config/planer_rooms.json (в контейнере /app/config)
DEFAULT_ROOMS_FILE = Path(__file__).resolve().parents[2] / "config" / "planer_rooms.json"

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

_create_lock = threading.Lock()  # api — один процесс (uvicorn): SELECT дедупа +
                                 # INSERT встречи serialize внутри него


class PlanerError(Exception):
    """Ошибка интеграции с HTTP-кодом для REST-слоя."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


_rooms_lock = threading.Lock()
_rooms_cache: tuple | None = None  # (stamp, norm_map, raw_keys) | None


def rooms_file_path() -> Path:
    """Файл сопоставления комнат: env PLANER_ROOMS_FILE или config/planer_rooms.json."""
    raw = (os.environ.get("PLANER_ROOMS_FILE") or "").strip()
    return Path(raw) if raw else DEFAULT_ROOMS_FILE


def _norm(value: str | None) -> str:
    return " ".join((value or "").strip().lower().split())


def _parse_rooms_file(path: Path) -> tuple[dict[str, str], list[str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("ожидался JSON-объект {\"комната портала\": \"пресет\"}")
    norm = {}
    keys = []
    for room, preset in raw.items():
        room_s, preset_s = str(room).strip(), str(preset).strip()
        if not room_s or not preset_s:
            raise ValueError(f"пустая комната или пресет: {room!r}: {preset!r}")
        norm[_norm(room_s)] = preset_s
        keys.append(room_s)
    if not norm:
        raise ValueError("пустая карта комнат")
    return norm, keys


def load_room_map() -> tuple[dict[str, str], list[str]]:
    """(normalized карта комнат->пресет, исходные названия комнат).

    Источник — файл rooms_file_path(); правка подхватывается без рестарта
    (кэш по mtime/size). Нет файла / битый JSON / пустая карта — warning и
    встроенный DEFAULT_ROOM_PRESETS.
    """
    global _rooms_cache
    path = rooms_file_path()
    try:
        st = path.stat()
        stamp = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    with _rooms_lock:
        if _rooms_cache is not None and _rooms_cache[0] == stamp:
            return _rooms_cache[1], _rooms_cache[2]
        if stamp is None:
            norm, keys = _norm_presets(DEFAULT_ROOM_PRESETS)
        else:
            try:
                norm, keys = _parse_rooms_file(path)
            except (OSError, ValueError) as e:
                log.warning("planer rooms: cannot read %s (%s) — "
                            "using built-in room map", path, e)
                norm, keys = _norm_presets(DEFAULT_ROOM_PRESETS)
        _rooms_cache = (stamp, norm, keys)
        return norm, keys


def _norm_presets(raw: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    return ({_norm(k): str(v).strip() for k, v in raw.items()}, list(raw))


def _preset_for_room(room: str) -> str:
    """Заголовок пресета для комнаты портала; PlanerError если комната неизвестна."""
    norm, keys = load_room_map()
    preset = norm.get(_norm(room))
    if preset is None:
        raise PlanerError(
            f"Неизвестная комната: {room!r}. Допустимы: {', '.join(keys)}", 400)
    return preset


def missing_room_presets() -> list[str]:
    """Заголовки пресетов из карты комнат, для которых нет ссылки в preset_links.

    Пресеты (Gold/Silver/VIP по умолчанию) — данные на сервере (не миграция):
    без них POST для комнаты отдаёт 409, и интеграция молча деградирует.
    """
    norm, _ = load_room_map()
    have = {_norm(p.title) for p in list_presets()}
    return [t for t in dict.fromkeys(norm.values()) if _norm(t) not in have]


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


def preset_join_for_room(room: str) -> tuple[str, str | None] | None:
    """(meeting_link, pwd) пресета по названию комнаты; None — нет/не настроен.

    Используется почтовой интеграцией: в ICS-приглашении портала комната
    приходит в LOCATION ("Room Vip"), а ссылка — в URL. Если URL нет,
    разрешаем комнату через ту же карту planer_rooms.json, что и портал.
    """
    try:
        return _room_join_info(room)
    except PlanerError:
        return None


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
    # SELECT дедупа + INSERT под одним локом: параллельные retry портала не
    # должны пройти проверку дедупа одновременно и создать двух близнецов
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
