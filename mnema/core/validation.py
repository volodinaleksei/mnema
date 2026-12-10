"""Ограничения длины строковых колонок (P2-1).

SQLite не проверяет ``VARCHAR(n)`` и молча принимает строку любой длины,
PostgreSQL — проверяет: слишком длинное значение роняло запись
``DataError``/500. Все входы, попадающие в колонки с лимитом, прогоняются
через :func:`clip_str` до записи в БД.

Длины ниже синхронизированы с ``mnema/core/models.py``; расхождение ловит
``tests/test_validation_limits.py``.
"""
from __future__ import annotations

import logging

log = logging.getLogger("mnema.validation")

# Job.topic
JOB_TOPIC_MAX = 512
# Job.note
JOB_NOTE_MAX = 255
# PresetLink.title
PRESET_TITLE_MAX = 255
# Segment.speaker_name
SPEAKER_NAME_MAX = 255
# VoiceProfile.employee_name / position
EMPLOYEE_NAME_MAX = 255
POSITION_MAX = 255
# VoiceProfile.employee_id
EMPLOYEE_ID_MAX = 64
# SessionEvent.event
EVENT_NAME_MAX = 64
# SessionEvent.detail (колонка Text, но журнал держим коротким: клиент/web-bot
# не должен раздувать строки событий и ответы карточки встречи)
EVENT_DETAIL_MAX = 1000


def clip_str(value: str | None, max_len: int, *, field: str) -> str | None:
    """Обрезать строку до ``max_len`` символов (как ``VARCHAR(n)`` в Postgres).

    ``None`` и пустая строка остаются как есть, значения в пределах лимита
    возвращаются без изменений. Обрезка логируется warning'ом, чтобы длинные
    входы (ICS/портал/веб-формы) не терялись молча.
    """
    if value is None:
        return None
    if len(value) <= max_len:
        return value
    clipped = value[:max(0, max_len)]
    log.warning("clipped %s to %s chars (was %s)", field, max_len, len(value))
    return clipped


def normalize_name(value: str | None, max_len: int = EMPLOYEE_NAME_MAX, *,
                   field: str = "employee_name") -> str:
    """Trim + clip имени человека; пустое после trim — ``ValueError`` (P3-9).

    Безымянный профиль попадал в реестр голосов и протокол как «человек без
    ФИО», поэтому вызывающий обязан отклонить такой ввод до записи в БД.
    """
    name = clip_str((value or "").strip(), max_len, field=field)
    if not name:
        raise ValueError("ФИО не может быть пустым")
    return name
