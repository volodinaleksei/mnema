"""Расписание (WEB «Работа → Расписание»): границы дня/недели в поясе APP_TZ,
выборка встреч на интервал и группировка по дням.

Времена хранятся в UTC; всё сопоставление с календарными днями — только в
локальном поясе оператора (APP_TZ), иначе вечерняя встреча попала бы в
«вчерашний» день. Часовые границы — aware datetime, чтобы одинаково работать
и с SQLite, и с Postgres (DateTime(timezone=True)).

Чистые функции (без БД) экспортируются и покрываются tests/test_schedule.py.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from sqlalchemy import select

from .db import get_session
from .models import Job
from .tz import app_tz, to_local

# отменённые встречи на календарь не выносим (их нет ни в плане, ни в факте);
# failed остаётся: сорвавшийся запуск или сбой обработки — сигнал оператору
HIDDEN_STATUSES = frozenset({"cancelled"})
# максимум чипов в ячейке недельной сетки (остальное — «+N ещё»)
CELL_MAX = 3
# дневная шкала: 08:00–19:00; вне шкалы встречи прижимаются к её краям
DAY_START_MIN = 8 * 60
DAY_END_MIN = 19 * 60
# встреча без end_at рисуется блоком этой длительности (мин)
MIN_BLOCK_MIN = 20
# высота блока и шаг дорожек в пикселях (совпадает с CSS .sched-block)
BLOCK_H_PX = 34
LANE_PX = 40


def parse_iso_date(value: str | None) -> dt.date | None:
    """`?day=YYYY-MM-DD` из query -> date; пустое/битое -> None."""
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value).strip())
    except ValueError:
        return None


def today_local(now: dt.datetime | None = None) -> dt.date:
    ref = now if now is not None else dt.datetime.now(dt.timezone.utc)
    return to_local(ref).date()


def resolve_range(day: str | None, week: str | None,
                  today: dt.date) -> tuple[dt.date, dt.date]:
    """`?day`/`?week` -> (выбранный день, понедельник его недели).

    День — источник истины: если задан `?day`, неделя берётся от него, даже
    если `?week` противоречит. `?week` без `?day` даёт понедельник этой недели
    (параметр приводится к понедельнику: четверг 10.12 -> 07.12). Битые даты и
    даты дальше ±370 дней от сегодня откатываются к сегодня — иначе окно
    календаря уезжает в произвольный год.
    """
    day_arg = parse_iso_date(day)
    week_arg = parse_iso_date(week)
    if day_arg is not None:
        selected = day_arg
    elif week_arg is not None:
        selected = week_arg - dt.timedelta(days=week_arg.weekday())
    else:
        selected = today
    if abs((selected - today).days) > 370:
        selected = today
    return selected, selected - dt.timedelta(days=selected.weekday())


def week_bounds(monday: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """[пн 00:00, пн+7 00:00) локального пояса как aware UTC-границы."""
    tz = app_tz()
    start = dt.datetime.combine(monday, dt.time.min, tzinfo=tz)
    return start.astimezone(dt.timezone.utc), (
        start + dt.timedelta(days=7)).astimezone(dt.timezone.utc)


def estimated_end(status: str) -> bool:
    """end_at — план, а не факт: у уже начавшейся/завершённой встречи конец
    мог сдвинуться (бот ждёт тишины, дедлайн duration_max_min)."""
    return status not in ("scheduled", "launching", "uploading")


def _row_to_item(row) -> dict:
    start_at, end_at, job_id, status, topic, source = row
    start_l = to_local(start_at)
    return {
        "id": job_id,
        "topic": topic or "",
        "status": status,
        "source": source,
        "start_l": start_l,
        "end_l": to_local(end_at),
        "estimated_end": estimated_end(status),
        "day": start_l.date(),
    }


def fetch_week(monday: dt.date):
    """Встречи с известным временем начала, стартующие в [пн, пн+7); без
    отменённых, по времени начала."""
    start_utc, end_utc = week_bounds(monday)
    with get_session() as s:
        rows = s.execute(
            select(Job.start_at, Job.end_at, Job.id, Job.status, Job.topic,
                   Job.source)
            .where(Job.start_at.is_not(None),
                   Job.start_at >= start_utc,
                   Job.start_at < end_utc,
                   Job.status.notin_(tuple(HIDDEN_STATUSES)))
            .order_by(Job.start_at.asc(), Job.id.asc())
        ).all()
    return [_row_to_item(r) for r in rows]


def group_by_day(items: list[dict]) -> dict[dt.date, list[dict]]:
    grouped: dict[dt.date, list[dict]] = defaultdict(list)
    for it in items:
        if it.get("day") is not None:
            grouped[it["day"]].append(it)
    return dict(grouped)


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    """Русская плюрализация числительных: 1 встреча, 2 встречи, 5 встреч."""
    n100, n10 = abs(n) % 100, abs(n) % 10
    if 11 <= n100 <= 14 or n10 == 0 or n10 >= 5:
        return many
    if n10 == 1:
        return one
    return few


def _day_minutes(value: dt.datetime) -> int:
    return value.hour * 60 + value.minute


def layout_day(day_items: list[dict],
               start_min: int = DAY_START_MIN,
               end_min: int = DAY_END_MIN,
               min_block_min: int = MIN_BLOCK_MIN) -> tuple[list[dict], int]:
    """Блоки дня на временной шкале [start_min, end_min) минут.

    Возвращает (blocks, lanes): left/width — проценты длины шкалы, lane —
    номер дорожки (пересекающиеся встречи не накладываются). Встреча целиком
    вне шкалы прижимается к ближайшему краю и помечается `clamped=True`
    (фактическое время — в тултипе). Встреча без конца рисуется блоком
    min_block_min минут. Число дорожек нужно для высоты контейнера.
    """
    span = end_min - start_min
    blocks: list[dict] = []
    lanes: list[int] = []  # окончание (мин) последней встречи каждой дорожки
    for it in sorted(day_items, key=lambda x: (x["start_l"], x["id"])):
        s = _day_minutes(it["start_l"])
        e = _day_minutes(it["end_l"]) if it.get("end_l") else s + min_block_min
        if e <= s:  # битые данные (конец <= начала) — рисуем короткий блок
            e = s + min_block_min
        if e <= start_min:
            cs = ce = start_min
        elif s >= end_min:
            cs = ce = end_min
        else:
            cs, ce = max(s, start_min), min(e, end_min)
        # lane считаем по фактическому времени (даже у прижатых к краю)
        lane = next((i for i, last in enumerate(lanes) if last <= s), None)
        if lane is None:
            lane = len(lanes)
            lanes.append(0)
        lanes[lane] = max(lanes[lane], e)
        blocks.append({
            "id": it["id"], "topic": it.get("topic", ""),
            "status": it["status"], "source": it.get("source", "zoom"),
            "start_l": it["start_l"], "end_l": it.get("end_l"),
            "estimated_end": bool(it.get("estimated_end")),
            # фактические минуты (до прижатия) — для JS-зума шкалы
            "s_min": s, "e_min": e,
            "left_pct": round((cs - start_min) / span * 100, 3),
            "width_pct": round((ce - cs) / span * 100, 3),
            "lane": lane,
            "clamped": cs != s or ce != e,
        })
    return blocks, max(1, len(lanes))


def build_view(items: list[dict], selected: dt.date,
               week_start: dt.date, today: dt.date,
               cell_max: int = CELL_MAX) -> dict:
    """Готовая к рендеру картина недели: шкала дня + 7 ячеек."""
    by_day = group_by_day(items)
    week_dates = [week_start + dt.timedelta(days=i) for i in range(7)]
    day_items = sorted(by_day.get(selected, []),
                       key=lambda it: (it["start_l"], it["id"]))
    day_blocks, day_lanes = layout_day(day_items)
    grid = []
    for d in week_dates:
        di = sorted(by_day.get(d, []), key=lambda it: (it["start_l"], it["id"]))
        grid.append({
            "date": d,
            # видимые чипы и спрятанные сверх cell_max («ещё N» раскрывает их
            # на месте; href у ссылки остаётся навигацией на случай без JS)
            "evs": di[:cell_max], "extra": di[cell_max:],
            "more": max(0, len(di) - cell_max),
            "count": len(di),
            "is_today": d == today,
            "is_selected": d == selected,
        })
    return {
        "selected": selected,
        "prev_day": selected - dt.timedelta(days=1),
        "next_day": selected + dt.timedelta(days=1),
        "week_start": week_start,
        "prev_week": week_start - dt.timedelta(days=7),
        "next_week": week_start + dt.timedelta(days=7),
        # тот же день недели, что выбран, но в соседних неделях (для ссылки)
        "prev_week_day": selected - dt.timedelta(days=7),
        "next_week_day": selected + dt.timedelta(days=7),
        "week_end": week_start + dt.timedelta(days=6),
        "today": today,
        "is_today": selected == today,
        "day_items": day_items,
        # блоки дня на шкале 8–19 и число дорожек для высоты контейнера
        "day_blocks": day_blocks,
        "day_lanes": day_lanes,
        "scale_start_min": DAY_START_MIN,
        "scale_end_min": DAY_END_MIN,
        "block_h_px": BLOCK_H_PX,
        "lane_px": LANE_PX,
        # подсказка про `*`: есть ли в дне плановое окончание
        "has_estimated_end": any(it["end_l"] and it["estimated_end"]
                                 for it in day_items),
        "day_scheduled": sum(1 for it in day_items if it["status"] == "scheduled"),
        "grid": grid,
        "week_count": len(items),
    }
