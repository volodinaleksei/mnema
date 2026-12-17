"""Recovery отложенных запусков после рестарта api (in-memory APScheduler)."""
import datetime as dt
import json
import os

import pytest
from sqlalchemy import create_engine, StaticPool

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    return engine


def _mk_job(status: str, start_at=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic="t", status=status, start_at=start_at)
        s.add(j)
        s.commit()
        return j.id


def _mk_naive_utc(dt_value: dt.datetime) -> dt.datetime:
    """SQLite (DateTime(timezone=True)) отдаёт сохранённый aware UTC наивно,
    в том виде, как его реально возвращает БД."""
    return(dt_value.replace(tzinfo=None))


@pytest.mark.parametrize("status", ["scheduled", "launching", "recording",
                                    "processing", "done", "failed", "cancelled"])
def test_reschedule_only_scheduled(db, monkeypatch, status):
    from mnema.core import scheduler
    pushed: list[tuple[int, dt.datetime]] = []
    monkeypatch.setattr(scheduler, "schedule_job_for",
                        lambda jid: pushed.append((jid, None)))
    ids = {status: _mk_job(status)}
    n = scheduler.reschedule_missed_jobs()
    if status == "scheduled":
        assert n == 1
        assert pushed == [(ids[status], None)]
    else:
        assert n == 0
        assert pushed == []


def test_reschedule_empty(db):
    from mnema.core import scheduler
    assert scheduler.reschedule_missed_jobs() == 0


def _ics(start: str, end: str) -> str:
    return ("BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:1@x\nSUMMARY:T\n"
            f"DTSTART:{start}\nDTEND:{end}\n"
            "DESCRIPTION:https://zoom.us/j/123456789\nEND:VEVENT\nEND:VCALENDAR")


def test_parse_ics_floating_times_use_app_tz(monkeypatch):
    """Floating (без Z и TZID) DTSTART/DTEND = локальное время (MSK):
    14:00-15:00 -> start 11:00 UTC, длительность 60 min, а не 3+1=4 часа."""
    from mnema.core import scheduler
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    evs = scheduler.parse_ics(_ics("20261001T140000", "20261001T150000"))
    assert len(evs) == 1
    assert evs[0]["start_at"] == dt.datetime(2026, 10, 1, 11, 0,
                                             tzinfo=dt.timezone.utc)
    assert evs[0]["duration_max_min"] == 60


def test_parse_ics_utc_times_passthrough(monkeypatch):
    from mnema.core import scheduler
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    evs = scheduler.parse_ics(_ics("20261001T140000Z", "20261001T150000Z"))
    assert evs[0]["start_at"] == dt.datetime(2026, 10, 1, 14, 0,
                                             tzinfo=dt.timezone.utc)
    assert evs[0]["duration_max_min"] == 60


def test_reschedule_survives_single_failure(db, monkeypatch):
    from mnema.core import scheduler
    ok_id = _mk_job("scheduled")
    boom_id = _mk_job("scheduled")

    def flaky(jid):
        if jid == boom_id:
            raise RuntimeError("boom")
    monkeypatch.setattr(scheduler, "schedule_job_for", flaky)
    # падение одной job не должно ронять обработку остальных
    assert scheduler.reschedule_missed_jobs() == 2


def test_enqueue_launch_past_goes_to_redis(db, monkeypatch):
    """Просроченный start_at -> прямой lpush в mnema:launch (без APScheduler)."""
    from mnema.core import jobs_launch

    class FakeRedis:
        pushes: list[tuple[str, str]] = []

        @classmethod
        def from_url(cls, url, **kwargs):
            return cls()

        def lpush(self, key, payload):
            FakeRedis.pushes.append((key, payload))

    FakeRedis.pushes = []
    monkeypatch.setattr("redis.Redis", FakeRedis)
    jid = _mk_job("scheduled")
    jobs_launch.enqueue_launch(jid, dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5))
    assert len(FakeRedis.pushes) == 1
    key, payload = FakeRedis.pushes[0]
    assert key == jobs_launch.LAUNCH_QUEUE_KEY


def test_enqueue_launch_skips_cancelled(db, monkeypatch):
    """Отменённая встреча не должна попасть в очередь, даже если date-job
    APScheduler по чей-то причине остался."""
    from mnema.core import jobs_launch

    class FakeRedis:
        pushes: list[tuple[str, str]] = []

        @classmethod
        def from_url(cls, url, **kwargs):
            return cls()

        def lpush(self, key, payload):
            FakeRedis.pushes.append((key, payload))

    FakeRedis.pushes = []
    monkeypatch.setattr("redis.Redis", FakeRedis)
    jid = _mk_job("cancelled")
    assert jobs_launch.enqueue_launch(
        jid, dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)) is False
    jobs_launch._push_launch(jid, dt.datetime.now(dt.timezone.utc), 1)
    assert FakeRedis.pushes == []


def test_cancel_job_removes_launch_datejob(db):
    from mnema.core.jobs_api import cancel_job, create_job
    from mnema.core.scheduler import get_scheduler

    j = create_job(meeting_id="123456789", topic="otmena",
                   start_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1))
    sch = get_scheduler()
    assert sch.get_job(f"launch:{j.id}") is not None
    cancel_job(j.id)
    assert sch.get_job(f"launch:{j.id}") is None
    assert sch.get_job(f"launch:{j.id}:retry") is None


def test_schedule_job_for_past_enqueues_immediately(db, monkeypatch):
    from mnema.core import scheduler, jobs_launch
    called: list[tuple[int, dt.datetime]] = []
    monkeypatch.setattr(jobs_launch, "enqueue_launch",
                        lambda jid, run_at: called.append((jid, run_at)) or True)
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)
    jid = _mk_job("scheduled", past)
    scheduler.schedule_job_for(jid)
    assert len(called) == 1
    assert called[0][0] == jid
    assert called[0][1] <= dt.datetime.now(dt.timezone.utc)


def test_schedule_job_for_too_old_fails_without_push(db, monkeypatch):
    from mnema.core import scheduler, jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job

    called: list[tuple[int, dt.datetime]] = []
    monkeypatch.setattr(jobs_launch, "enqueue_launch",
                        lambda jid, run_at: called.append((jid, run_at)) or True)
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    jid = _mk_job("scheduled", old)
    scheduler.schedule_job_for(jid)
    assert called == []
    with get_session() as s:
        job = s.get(Job, jid)
        assert job.status == "failed"
        assert job.fail_reason == "launch_missed"


def test_scheduler_has_misfire_grace():
    from mnema.core import scheduler
    assert scheduler.get_scheduler()._job_defaults["misfire_grace_time"] == 3600


def test_enqueue_launch_too_old_fails_without_push(db, monkeypatch):
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job

    pushed: list[dict] = []
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: pushed.append(payload) or True)
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    jid = _mk_job("scheduled", old)
    assert jobs_launch.enqueue_launch(jid, dt.datetime.now(dt.timezone.utc)) is False
    assert pushed == []
    with get_session() as s:
        job = s.get(Job, jid)
        assert job.status == "failed" and job.fail_reason == "launch_missed"


def test_schedule_job_for_future_respects_prejoin(db, monkeypatch):
    from mnema.core import scheduler, jobs_launch
    called: list[tuple[int, dt.datetime]] = []
    monkeypatch.setenv("BOT_PREJOIN_SECONDS", "120")
    monkeypatch.setattr(jobs_launch, "enqueue_launch",
                        lambda jid, run_at: called.append((jid, run_at)) or True)
    expected = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)
    jid = _mk_job("scheduled", _mk_naive_utc(expected))
    scheduler.schedule_job_for(jid)
    assert len(called) == 1
    delta = abs((called[0][1] - (expected - dt.timedelta(seconds=120))).total_seconds())
    assert delta < 1  # наивный datetime из SQLite = UTC, без повторного СДВИГА


def test_schedule_job_for_default_prejoin_is_seven_minutes(db, monkeypatch):
    """Без BOT_PREJOIN_SECONDS bot подключается за 420 с до start_at."""
    from mnema.core import scheduler, jobs_launch
    called: list[tuple[int, dt.datetime]] = []
    monkeypatch.delenv("BOT_PREJOIN_SECONDS", raising=False)
    monkeypatch.setattr(jobs_launch, "enqueue_launch",
                        lambda jid, run_at: called.append((jid, run_at)) or True)
    expected = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)
    jid = _mk_job("scheduled", _mk_naive_utc(expected))
    scheduler.schedule_job_for(jid)
    assert len(called) == 1
    delta = abs((called[0][1] - (expected - dt.timedelta(seconds=420))).total_seconds())
    assert delta < 1


def test_schedule_job_for_naive_utc_not_shifted_by_app_tz(db, monkeypatch):
    """Регрессия встречи 56: 14:00 MSK -> run_at 13:58 UTC, а не на 3 часа раньше."""
    from mnema.core import scheduler, jobs_launch
    called: list[tuple[int, dt.datetime]] = []
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    monkeypatch.setenv("BOT_PREJOIN_SECONDS", "120")
    monkeypatch.setattr(jobs_launch, "enqueue_launch",
                        lambda jid, run_at: called.append((jid, run_at)) or True)
    start = dt.datetime(2099, 1, 1, 14, 0, tzinfo=dt.timezone.utc)  # хранится как UTC
    jid = _mk_job("scheduled", start.replace(tzinfo=None))
    scheduler.schedule_job_for(jid)
    assert len(called) == 1
    assert called[0][1] == start - dt.timedelta(seconds=120)


def test_reschedule_end_to_end_past_job_pushes_launch(db, monkeypatch):
    """Просроченная scheduled job после «рестарта» попадает в очередь запуска."""
    from mnema.core import scheduler, jobs_launch

    pushed: list[dict] = []

    class FakeRedis:
        @classmethod
        def from_url(cls, url, **kwargs):
            return cls()

        def lpush(self, key, payload):
            pushed.append({"key": key, **json.loads(payload)})

    monkeypatch.setattr("redis.Redis", FakeRedis)
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=3)
    jid = _mk_job("scheduled", past)
    assert scheduler.reschedule_missed_jobs() == 1
    assert len(pushed) == 1
    assert pushed[0]["key"] == jobs_launch.LAUNCH_QUEUE_KEY
    assert pushed[0]["job_id"] == jid


def test_stalled_launching_fails(db, monkeypatch):
    from mnema.core import pipeline
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent

    monkeypatch.setenv("LAUNCHING_STALL_MIN", "30")
    jid = _mk_job("launching",
                  dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1))
    # фикс 12.2026: база watchdog'а — момент постановки в очередь запуска
    # (событие status:launching пишет _claim_launch_in), не плановый start_at
    with get_session() as s:
        s.add(SessionEvent(job_id=jid, event="status:launching",
                           ts=dt.datetime.now(dt.timezone.utc)
                           - dt.timedelta(hours=1),
                           detail="запуск поставлен в очередь"))
        s.commit()
    stops: list[tuple[int, str | None]] = []
    monkeypatch.setattr("mnema.core.jobs_launch.request_stop",
                        lambda jid, reason=None: stops.append((jid, reason)) or True)
    assert pipeline.stalled_launching_watch() == 1
    assert stops == [(jid, "launch_timeout")]
    with get_session() as s:
        job = s.get(Job, jid)
        assert job.status == "failed"
        assert job.fail_reason == "launch_timeout"


def test_stalled_launching_not_killed_by_old_start_at_after_restart(db, monkeypatch):
    """Регрессия 12.2026: после простоя reschedule_missed_jobs переналаживает
    просроченную (в окне LAUNCH_MAX_LATE_MIN) встречу в launching — относительно
    старого start_at watchdog убивал бы запуск, который только что честно
    поставили в очередь. База — время события status:launching."""
    from mnema.core import pipeline
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent

    monkeypatch.setenv("LAUNCHING_STALL_MIN", "30")
    jid = _mk_job("launching",
                  dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1))
    with get_session() as s:
        s.add(SessionEvent(job_id=jid, event="status:launching",
                           ts=dt.datetime.now(dt.timezone.utc)))
        s.commit()
    assert pipeline.stalled_launching_watch() == 0


def test_fresh_launching_not_failed(db, monkeypatch):
    from mnema.core import pipeline
    monkeypatch.setenv("LAUNCHING_STALL_MIN", "30")
    _mk_job("launching", dt.datetime.now(dt.timezone.utc))
    assert pipeline.stalled_launching_watch() == 0


def test_maintenance_tick_survives_failing_step(db, monkeypatch, caplog):
    """Отказ одного шага (напр. БД заблокирована) не должен пропускать
    остаток тика: drain команд, GC загрузок, retention, ретраи экспорта."""
    import logging
    caplog.set_level(logging.ERROR)
    import mnema.core.pipeline as pipeline
    import mnema.core.jobs_launch as jl
    calls: list[str] = []

    def _boom(*a, **kw):
        raise RuntimeError("db locked")

    monkeypatch.setattr(pipeline, "review_timeout_check", _boom)
    monkeypatch.setattr(jl, "drain_pending_commands",
                        lambda limit=20: calls.append("drain") or 0)
    monkeypatch.setattr(jl, "request_session_healthcheck", lambda: None)
    from mnema.core.scheduler import maintenance_job
    maintenance_job()
    assert "drain" in calls
    assert "review_timeout_check failed" in caplog.text
