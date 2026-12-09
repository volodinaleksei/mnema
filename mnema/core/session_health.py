"""Приём результата health-check Zoom-сессии от web-bot (FT-24).

web-bot выполняет проверку профиля и кладёт результат в redis-список
`mnema:session_health` (см. web-bot/src/index.js). Здесь результат
переносится в таблицу `session_health`, которую читают /health и дашборд.
Без redis функция молча ничего не делает — проверка не должна ронять api.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

from sqlalchemy import select

from .db import get_session
from .models import SessionHealth

QUEUE_KEY = "mnema:session_health"
log = logging.getLogger("mnema.session_health")


def _parse_ts(raw: object) -> dt.datetime:
    """ISO-время из web-bot -> aware UTC; битое/пустое — текущий момент."""
    if raw:
        try:
            value = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return value if value.tzinfo else value.replace(
                tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    return dt.datetime.now(dt.timezone.utc)


def to_iso(value: dt.datetime | None) -> str | None:
    """Единый формат времени для API: ISO с UTC-смещением."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.isoformat()


def record_result(ok: bool, checked_ts: object = None,
                  detail: str | None = None) -> None:
    with get_session() as s:
        s.add(SessionHealth(ok=bool(ok), checked_ts=_parse_ts(checked_ts),
                            detail=detail))
        s.commit()


def drain_results(limit: int = 20) -> int:
    """Забирает накопившиеся результаты из redis. Возвращает число записей.

    Нет redis / битый payload — не ошибка для api (нулевой результат).
    """
    try:
        from redis import Redis

        from .queue import redis_url
        client = Redis.from_url(redis_url(), socket_connect_timeout=1)
    except Exception as e:  # noqa: BLE001 — очередь опциональна
        log.debug("session_health: redis недоступен: %s", e)
        return 0
    rows: list[SessionHealth] = []
    for _ in range(max(0, int(limit))):
        try:
            raw = client.rpop(QUEUE_KEY)
        except Exception as e:  # noqa: BLE001
            log.debug("session_health: rpop не удался: %s", e)
            break
        if not raw:
            break
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("session_health: битый payload: %r", raw)
            continue
        if not isinstance(data, dict):
            log.warning("session_health: неподходящий payload: %r", raw)
            continue
        rows.append(SessionHealth(
            ok=bool(data.get("ok")), checked_ts=_parse_ts(data.get("ts")),
            detail=data.get("detail")))
    if rows:
        with get_session() as s:
            s.add_all(rows)
            s.commit()
    return len(rows)


def latest() -> SessionHealth | None:
    with get_session() as s:
        return s.scalars(select(SessionHealth).order_by(
            SessionHealth.checked_ts.desc())).first()
