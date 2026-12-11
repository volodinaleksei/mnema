"""Расписание (WEB «Работа → Расписание»): границы недели в МСК, выборка,
группировка по дням и страница /schedule."""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ.setdefault("APP_TZ", "Europe/Moscow")

from mnema.core.schedule import (build_view, day_bounds, fetch_week,
                                 group_by_day, item_from_job, parse_iso_date,
                                 plural_ru, week_bounds)
from mnema.core.tz import to_local


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _mk_job(**kw):
    from mnema.core.models import Job
    defaults = dict(topic="Планёрка", status="scheduled", source="zoom")
    defaults.update(kw)
    return Job(**defaults)


def _add(*jobs):
    from mnema.core.db import get_session
    with get_session() as s:
        for j in jobs:
            s.add(j)
        s.commit()
    return [j.id for j in jobs]


def _msk_day_hour(day: dt.date, hour: int) -> dt.datetime:
    """aware UTC для hour:00 локального дня (Europe/Moscow, UTC+3)."""
    return dt.datetime.combine(day, dt.time(hour), tzinfo=dt.timezone(
        dt.timedelta(hours=3))).astimezone(dt.timezone.utc)


def _today_local() -> dt.date:
    return to_local(dt.datetime.now(dt.timezone.utc)).date()


# ---------- чистые функции ----------

def test_parse_iso_date_valid():
    assert parse_iso_date("2026-12-11") == dt.date(2026, 12, 11)


def test_parse_iso_date_invalid_and_empty():
    assert parse_iso_date("11.12.2026") is None
    assert parse_iso_date("") is None
    assert parse_iso_date(None) is None


def test_week_bounds_are_monday_midnight_local():
    start, end = week_bounds(dt.date(2026, 12, 7))
    assert to_local(start) == dt.datetime(2026, 12, 7, 0, 0,
                                          tzinfo=to_local(start).tzinfo)
    assert (end - start) == dt.timedelta(days=7)


def test_day_bounds_are_day_midnight_local():
    start, end = day_bounds(dt.date(2026, 12, 11))
    assert to_local(start).hour == 0 and to_local(start).minute == 0
    assert (end - start) == dt.timedelta(days=1)


def test_plural_ru_forms():
    assert plural_ru(1, "встреча", "встречи", "встреч") == "встреча"
    assert plural_ru(2, "встреча", "встречи", "встреч") == "встречи"
    assert plural_ru(5, "встреча", "встречи", "встреч") == "встреч"
    assert plural_ru(11, "встреча", "встречи", "встреч") == "встреч"
    assert plural_ru(21, "встреча", "встречи", "встреч") == "встреча"


def _item(job_id, start_l, **kw):
    it = {"id": job_id, "topic": "", "status": "scheduled", "source": "zoom",
          "start_l": start_l, "end_l": None, "estimated_end": False,
          "day": start_l.date()}
    it.update(kw)
    return it


def test_group_by_day_groups_by_day_key():
    a = _item(1, dt.datetime(2026, 12, 11, 10, 0))
    b = _item(2, dt.datetime(2026, 12, 11, 12, 0))
    c = _item(3, dt.datetime(2026, 12, 12, 9, 0))
    g = group_by_day([a, b, c])
    assert [it["id"] for it in g[dt.date(2026, 12, 11)]] == [1, 2]
    assert [it["id"] for it in g[dt.date(2026, 12, 12)]] == [3]


def test_group_by_day_skips_items_without_day():
    it = _item(1, dt.datetime(2026, 12, 11, 10, 0))
    it["day"] = None
    assert group_by_day([it]) == {}


def test_item_from_job_estimated_end_for_past_meetings():
    j = _mk_job(id=5, status="done",
                start_at=_msk_day_hour(dt.date(2026, 12, 10), 10),
                end_at=_msk_day_hour(dt.date(2026, 12, 10), 11))
    it = item_from_job(j)
    assert it["estimated_end"] is True
    assert it["day"] == dt.date(2026, 12, 10)


def test_item_from_job_scheduled_end_is_plan_not_estimate():
    j = _mk_job(id=6, status="scheduled",
                start_at=_msk_day_hour(dt.date(2026, 12, 11), 10),
                end_at=_msk_day_hour(dt.date(2026, 12, 11), 11))
    assert item_from_job(j)["estimated_end"] is False


def test_build_view_day_and_week_navigation():
    view = build_view([], dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 11))
    assert view["prev_day"] == dt.date(2026, 12, 9)
    assert view["next_day"] == dt.date(2026, 12, 11)
    assert view["prev_week"] == dt.date(2026, 11, 30)
    assert view["next_week"] == dt.date(2026, 12, 14)
    assert view["week_end"] == dt.date(2026, 12, 13)
    assert view["prev_week_day"] == dt.date(2026, 12, 3)
    assert view["is_today"] is False


def test_build_view_grid_dates_and_flags():
    view = build_view([], dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 11))
    assert [c["date"] for c in view["grid"]] == [
        dt.date(2026, 12, 7) + dt.timedelta(days=i) for i in range(7)]
    today_cell = next(c for c in view["grid"] if c["is_today"])
    sel_cell = next(c for c in view["grid"] if c["is_selected"])
    assert today_cell["date"] == dt.date(2026, 12, 11)
    assert sel_cell["date"] == dt.date(2026, 12, 10)


def test_build_view_items_sorted_by_start():
    late = _item(1, dt.datetime(2026, 12, 10, 15, 0))
    early = _item(2, dt.datetime(2026, 12, 10, 9, 0))
    view = build_view([late, early], dt.date(2026, 12, 10),
                      dt.date(2026, 12, 7), dt.date(2026, 12, 10))
    assert [it["id"] for it in view["day_items"]] == [2, 1]
    cell = view["grid"][3]
    assert [it["id"] for it in cell["evs"]] == [2, 1]


def test_build_view_cell_max_truncates_with_more_count():
    items = [_item(i, dt.datetime(2026, 12, 10, 8 + i, 0)) for i in range(5)]
    view = build_view(items, dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 10), cell_max=3)
    cell = view["grid"][3]
    assert len(cell["evs"]) == 3
    assert cell["more"] == 2
    assert cell["count"] == 5
    # полоска дня не ограничена cell_max
    assert len(view["day_items"]) == 5


def test_build_view_day_scheduled_counts_only_scheduled():
    items = [
        _item(1, dt.datetime(2026, 12, 10, 9, 0)),
        _item(2, dt.datetime(2026, 12, 10, 10, 0), status="done"),
    ]
    view = build_view(items, dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 10))
    assert view["day_scheduled"] == 1


# ---------- выборка из БД ----------

def test_fetch_week_returns_only_week_starting_jobs(client):
    today = dt.date(2026, 12, 11)
    monday = dt.date(2026, 12, 7)
    inside = _mk_job(topic="В неделе",
                     start_at=_msk_day_hour(dt.date(2026, 12, 9), 10))
    before = _mk_job(topic="До недели",
                     start_at=_msk_day_hour(dt.date(2026, 12, 6), 23))
    no_time = _mk_job(topic="Без времени", start_at=None)
    _add(inside, before, no_time)
    ids = {it["id"] for it in fetch_week(monday)}
    assert inside.id in ids
    assert before.id not in ids
    assert no_time.id not in ids


def test_fetch_week_excludes_cancelled_keeps_failed(client):
    monday = dt.date(2026, 12, 7)
    ok = _mk_job(topic="Обычная",
                 start_at=_msk_day_hour(dt.date(2026, 12, 8), 14))
    cancelled = _mk_job(topic="Отменённая", status="cancelled",
                        start_at=_msk_day_hour(dt.date(2026, 12, 8), 12))
    failed = _mk_job(topic="Упавшая", status="failed",
                     start_at=_msk_day_hour(dt.date(2026, 12, 8), 13))
    _add(ok, cancelled, failed)
    topics = {it["topic"] for it in fetch_week(monday)}
    # отменённая скрыта, упавшая видна (красный бейдж — сигнал оператору)
    assert topics == {"Обычная", "Упавшая"}


def test_fetch_week_boundary_next_monday_excluded(client):
    monday = dt.date(2026, 12, 7)
    inside = _mk_job(topic="Вс 23:59",
                     start_at=dt.datetime.combine(
                         dt.date(2026, 12, 13), dt.time(23, 59),
                         tzinfo=dt.timezone(dt.timedelta(hours=3))
                     ).astimezone(dt.timezone.utc))
    outside = _mk_job(topic="Пн 00:00 следующей",
                      start_at=_msk_day_hour(dt.date(2026, 12, 14), 0))
    _add(inside, outside)
    topics = {it["topic"] for it in fetch_week(monday)}
    assert topics == {"Вс 23:59"}


# ---------- страница /schedule ----------

def test_schedule_page_lists_job_of_today(client, monkeypatch):
    today = _today_local()
    jid, = _add(_mk_job(topic="Сегодняшняя планёрка",
                        start_at=_msk_day_hour(today, 10)))
    r = client.get("/schedule")
    assert r.status_code == 200
    assert "Сегодняшняя планёрка" in r.text
    assert f"/jobs/{jid}" in r.text
    assert "Расписание" in r.text


def test_schedule_page_hides_cancelled(client):
    today = _today_local()
    _add(_mk_job(topic="Отменённая встреча", status="cancelled",
                 start_at=_msk_day_hour(today, 10)))
    r = client.get("/schedule")
    assert "Отменённая встреча" not in r.text


def test_schedule_day_param_switches_day(client):
    day = _today_local() - dt.timedelta(days=10)  # вне текущей недели
    jid, = _add(_mk_job(topic="Давняя встреча",
                        start_at=_msk_day_hour(day, 15)))
    r_today = client.get("/schedule")
    assert "Давняя встреча" not in r_today.text
    r_day = client.get(f"/schedule?day={day.isoformat()}")
    assert r_day.status_code == 200
    assert "Давняя встреча" in r_day.text
    assert f"/jobs/{jid}" in r_day.text


def test_schedule_week_param_shows_other_week(client):
    today = _today_local()
    monday = today - dt.timedelta(days=today.weekday())
    prev_monday = monday - dt.timedelta(days=7)
    _add(_mk_job(topic="Прошлая неделя",
                 start_at=_msk_day_hour(prev_monday + dt.timedelta(days=2),
                                        11)))
    r = client.get(f"/schedule?week={prev_monday.isoformat()}")
    assert r.status_code == 200
    assert "Прошлая неделя" in r.text


def test_schedule_bad_dates_fall_back_to_today(client):
    r = client.get("/schedule?day=не-дата&week=мусор")
    assert r.status_code == 200


def test_schedule_far_dates_clamped_to_today(client):
    r = client.get("/schedule?week=1999-01-04&day=1999-01-05")
    assert r.status_code == 200
    assert "1999" not in r.text


def test_schedule_nav_links_present(client):
    r = client.get("/schedule")
    assert "Предыдущий день" in r.text
    assert "Следующий день" in r.text
    assert "Предыдущая неделя" in r.text
    assert "Следующая неделя" in r.text


def test_schedule_empty_day_shows_empty_state(client):
    r = client.get("/schedule")
    assert "На этот день встреч нет" in r.text


def test_schedule_more_marker_for_many_meetings(client):
    today = _today_local()
    for i in range(5):
        _add(_mk_job(topic=f"Плотная {i}",
                     start_at=_msk_day_hour(today, 6 + i)))
    r = client.get("/schedule")
    assert "ещё 2" in r.text
