"""Расписание (WEB «Работа → Расписание»): границы недели в МСК, выборка,
группировка по дням и страница /schedule."""
import datetime as dt
import os
import re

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

from mnema.core.schedule import (build_view, estimated_end, fetch_week,
                                 group_by_day, layout_day, parse_iso_date,
                                 plural_ru, resolve_range, week_bounds)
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


def test_resolve_range_day_is_source_of_truth():
    today = dt.date(2026, 12, 11)
    selected, monday = resolve_range("2026-12-16", "2026-11-30", today)
    assert selected == dt.date(2026, 12, 16)
    assert monday == dt.date(2026, 12, 14)


def test_resolve_range_week_normalized_to_monday():
    today = dt.date(2026, 12, 11)
    # четверг 10.12 -> понедельник той же недели (07.12)
    selected, monday = resolve_range(None, "2026-12-10", today)
    assert selected == dt.date(2026, 12, 7)
    assert monday == dt.date(2026, 12, 7)


def test_resolve_range_week_only_selects_its_monday():
    today = dt.date(2026, 12, 11)
    selected, monday = resolve_range(None, "2026-12-14", today)
    assert selected == dt.date(2026, 12, 14)
    assert monday == dt.date(2026, 12, 14)


def test_resolve_range_defaults_to_today():
    today = dt.date(2026, 12, 11)
    assert resolve_range(None, None, today) == (today, dt.date(2026, 12, 7))


def test_resolve_range_bad_dates_fall_back_to_today():
    today = dt.date(2026, 12, 11)
    assert resolve_range("мусор", "2026-13-40", today) == (
        today, dt.date(2026, 12, 7))


def test_resolve_range_far_date_clamped_to_today():
    today = dt.date(2026, 12, 11)
    selected, monday = resolve_range("1999-01-05", None, today)
    assert selected == today
    assert monday == dt.date(2026, 12, 7)


def test_estimated_end_for_started_or_done_meetings():
    assert estimated_end("done") is True
    assert estimated_end("processing") is True
    assert estimated_end("recording") is True


def test_estimated_end_false_for_planned_meetings():
    assert estimated_end("scheduled") is False
    assert estimated_end("uploading") is False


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


def test_build_view_cell_extra_holds_hidden_items():
    items = [_item(i, dt.datetime(2026, 12, 10, 8 + i, 0)) for i in range(5)]
    view = build_view(items, dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 10), cell_max=3)
    cell = view["grid"][3]
    assert [it["id"] for it in cell["extra"]] == [3, 4]
    # evs и extra вместе покрывают весь день без дубликатов
    ids = {it["id"] for it in cell["evs"]} | {it["id"] for it in cell["extra"]}
    assert ids == {0, 1, 2, 3, 4}


def test_build_view_cell_extra_empty_when_under_limit():
    items = [_item(1, dt.datetime(2026, 12, 10, 9, 0))]
    view = build_view(items, dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 10))
    assert view["grid"][3]["extra"] == []
    assert view["grid"][3]["more"] == 0


def test_build_view_day_scheduled_counts_only_scheduled():
    items = [
        _item(1, dt.datetime(2026, 12, 10, 9, 0)),
        _item(2, dt.datetime(2026, 12, 10, 10, 0), status="done"),
    ]
    view = build_view(items, dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 10))
    assert view["day_scheduled"] == 1


def test_build_view_has_estimated_end_any_item():
    past = _item(1, dt.datetime(2026, 12, 10, 9, 0), status="done",
                 end_l=dt.datetime(2026, 12, 10, 10, 0), estimated_end=True)
    planned = _item(2, dt.datetime(2026, 12, 10, 11, 0),
                    end_l=dt.datetime(2026, 12, 10, 12, 0))
    view = build_view([planned], dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 10))
    assert view["has_estimated_end"] is False
    view2 = build_view([past, planned], dt.date(2026, 12, 10),
                       dt.date(2026, 12, 7), dt.date(2026, 12, 10))
    assert view2["has_estimated_end"] is True


# ---------- шкала дня: layout_day ----------

def test_layout_day_position_and_width():
    # 10:00–11:00 на шкале 8:00–19:00 (660 мин): left=(600-480)/660, width=60/660
    items = [_item(1, dt.datetime(2026, 12, 10, 10, 0),
                   end_l=dt.datetime(2026, 12, 10, 11, 0))]
    blocks, lanes = layout_day(items)
    assert len(blocks) == 1
    assert blocks[0]["left_pct"] == pytest.approx(18.182, abs=0.001)
    assert blocks[0]["width_pct"] == pytest.approx(9.091, abs=0.001)
    assert blocks[0]["lane"] == 0
    assert blocks[0]["clamped"] is False
    assert lanes == 1


def test_layout_day_no_end_gets_min_block():
    items = [_item(1, dt.datetime(2026, 12, 10, 10, 0))]  # end_l=None
    blocks, _ = layout_day(items)
    assert blocks[0]["width_pct"] == pytest.approx(20 / 660 * 100, abs=0.001)


def test_layout_day_clamped_before_scale():
    early = _item(1, dt.datetime(2026, 12, 10, 7, 0),
                  end_l=dt.datetime(2026, 12, 10, 7, 30))
    blocks, _ = layout_day([early])
    assert blocks[0]["left_pct"] == 0.0
    assert blocks[0]["width_pct"] == 0.0
    assert blocks[0]["clamped"] is True


def test_layout_day_partial_overlap_with_scale():
    # 07:30–08:30: видна часть 8:00–8:30
    it = _item(1, dt.datetime(2026, 12, 10, 7, 30),
               end_l=dt.datetime(2026, 12, 10, 8, 30))
    blocks, _ = layout_day([it])
    assert blocks[0]["left_pct"] == 0.0
    assert blocks[0]["width_pct"] == pytest.approx(30 / 660 * 100, abs=0.001)
    assert blocks[0]["clamped"] is True


def test_layout_day_clamped_after_scale():
    late = _item(1, dt.datetime(2026, 12, 10, 20, 0),
                 end_l=dt.datetime(2026, 12, 10, 21, 0))
    blocks, _ = layout_day([late])
    assert blocks[0]["left_pct"] == 100.0
    assert blocks[0]["width_pct"] == 0.0
    assert blocks[0]["clamped"] is True


def test_layout_day_overlaps_get_separate_lanes():
    a = _item(1, dt.datetime(2026, 12, 10, 10, 0),
              end_l=dt.datetime(2026, 12, 10, 11, 0))
    b = _item(2, dt.datetime(2026, 12, 10, 10, 30),
              end_l=dt.datetime(2026, 12, 10, 11, 30))
    blocks, lanes = layout_day([a, b])
    assert lanes == 2
    assert {blk["lane"] for blk in blocks} == {0, 1}


def test_layout_day_sequential_share_one_lane():
    a = _item(1, dt.datetime(2026, 12, 10, 10, 0),
              end_l=dt.datetime(2026, 12, 10, 11, 0))
    b = _item(2, dt.datetime(2026, 12, 10, 11, 0),
              end_l=dt.datetime(2026, 12, 10, 12, 0))
    blocks, lanes = layout_day([a, b])
    assert lanes == 1
    assert {blk["lane"] for blk in blocks} == {0}


def test_layout_day_bad_end_before_start_is_fixed():
    it = _item(1, dt.datetime(2026, 12, 10, 10, 0),
               end_l=dt.datetime(2026, 12, 10, 9, 0))
    blocks, _ = layout_day([it])
    assert blocks[0]["width_pct"] == pytest.approx(20 / 660 * 100, abs=0.001)


def test_layout_day_empty():
    blocks, lanes = layout_day([])
    assert blocks == []
    assert lanes == 1


def test_layout_day_actual_minutes_inside_scale():
    it = _item(1, dt.datetime(2026, 12, 10, 10, 0),
               end_l=dt.datetime(2026, 12, 10, 10, 30))
    blocks, _ = layout_day([it])
    assert blocks[0]["s_min"] == 600
    assert blocks[0]["e_min"] == 630


def test_layout_day_actual_minutes_not_clamped():
    # 07:30–08:30 прижата к краю шкалы, но фактические минуты сохраняются
    it = _item(1, dt.datetime(2026, 12, 10, 7, 30),
               end_l=dt.datetime(2026, 12, 10, 8, 30))
    blocks, _ = layout_day([it])
    assert blocks[0]["s_min"] == 450
    assert blocks[0]["e_min"] == 510


def test_layout_day_actual_minutes_no_end_uses_min_block():
    it = _item(1, dt.datetime(2026, 12, 10, 10, 0))  # end_l=None
    blocks, _ = layout_day([it])
    assert blocks[0]["s_min"] == 600
    assert blocks[0]["e_min"] == 620


def test_build_view_day_blocks_and_scale():
    a = _item(1, dt.datetime(2026, 12, 10, 10, 0),
              end_l=dt.datetime(2026, 12, 10, 11, 0))
    b = _item(2, dt.datetime(2026, 12, 10, 10, 30),
              end_l=dt.datetime(2026, 12, 10, 11, 30))
    view = build_view([a, b], dt.date(2026, 12, 10), dt.date(2026, 12, 7),
                      dt.date(2026, 12, 10))
    assert len(view["day_blocks"]) == 2
    assert view["day_lanes"] == 2
    assert view["scale_start_min"] == 8 * 60
    assert view["scale_end_min"] == 19 * 60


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


_MONTHS_RU = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
              'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря']


def _ru_date(d: dt.date) -> str:
    return f"{d.day} {_MONTHS_RU[d.month - 1]} {d.year}"


def _titles(html: str) -> list[str]:
    """Заголовки дня и недели: первые два <strong> страницы расписания."""
    return re.findall(r"<strong>(.*?)</strong>", html)


def test_schedule_week_param_normalized_to_monday(client):
    today = _today_local()
    monday = today - dt.timedelta(days=today.weekday())
    thursday = monday + dt.timedelta(days=3)
    r = client.get(f"/schedule?week={thursday.isoformat()}")
    titles = _titles(r.text)
    # четверг в ?week= не сдвигает сетку: день и неделя — от понедельника
    assert titles[0] == _ru_date(monday)
    assert titles[1] == (f"{_ru_date(monday)} — "
                         f"{_ru_date(monday + dt.timedelta(days=6))}")


def test_schedule_grid_first_column_is_monday(client):
    today = _today_local()
    monday = today - dt.timedelta(days=today.weekday())
    thursday = monday + dt.timedelta(days=3)
    r = client.get(f"/schedule?week={thursday.isoformat()}")
    assert re.search(
        r'sched-cell-dow">Пн</span>\s*<span class="sched-cell-num[^"]*">'
        f'{monday.day}<', r.text) is not None


def test_schedule_day_wins_over_inconsistent_week(client):
    today = _today_local()
    monday = today - dt.timedelta(days=today.weekday())
    other_week = monday + dt.timedelta(days=21)
    r = client.get(f"/schedule?day={monday.isoformat()}"
                   f"&week={other_week.isoformat()}")
    titles = _titles(r.text)
    assert titles[0] == _ru_date(monday)
    assert titles[1] == (f"{_ru_date(monday)} — "
                         f"{_ru_date(monday + dt.timedelta(days=6))}")


def test_schedule_star_hint_when_estimated_end(client):
    today = _today_local()
    _add(_mk_job(topic="Прошедшая", status="done",
                 start_at=_msk_day_hour(today, 9),
                 end_at=_msk_day_hour(today, 10)))
    r = client.get("/schedule")
    assert "плановое" in r.text


def test_schedule_no_star_hint_for_planned_only(client):
    today = _today_local()
    _add(_mk_job(topic="Планируемая", status="scheduled",
                 start_at=_msk_day_hour(today, 23),
                 end_at=_msk_day_hour(today, 23)))
    r = client.get("/schedule")
    assert "плановое" not in r.text


def test_schedule_day_view_renders_scale(client):
    today = _today_local()
    _add(_mk_job(topic="Утренняя", status="scheduled",
                 start_at=_msk_day_hour(today, 10),
                 end_at=_msk_day_hour(today, 11)))
    r = client.get("/schedule")
    assert "sched-timeline" in r.text
    assert "sched-block" in r.text
    assert ">08<" in r.text and ">19<" in r.text  # подписи краёв шкалы


def test_schedule_now_line_only_for_today(client):
    today = _today_local()
    _add(_mk_job(topic="Сейчас", start_at=_msk_day_hour(today, 10),
                 end_at=_msk_day_hour(today, 11)))
    r = client.get("/schedule")
    assert 'id="schedNow"' in r.text
    assert re.search(r'data-now-min="\d+"', r.text) is not None
    other = today - dt.timedelta(days=10)
    r2 = client.get(f"/schedule?day={other.isoformat()}")
    assert 'id="schedNow"' not in r2.text


def test_schedule_evening_job_clamped_to_scale_edge(client):
    today = _today_local()
    jid, = _add(_mk_job(topic="Вечерняя", status="scheduled",
                        start_at=_msk_day_hour(today, 21),
                        end_at=_msk_day_hour(today, 22)))
    r = client.get("/schedule")
    assert "Вечерняя" in r.text
    assert "is-clamped" in r.text
    assert "прижат к краю" in r.text
    assert f"/jobs/{jid}" in r.text
