"""Выборка следующей встречи той же комнаты для удержания web-bot."""
import os

os.environ.setdefault("DATA_DIR", "/tmp/test-room-hold-data")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-room-hold-archive")
os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

import datetime as dt  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import create_engine, StaticPool  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.delenv("ROOM_HOLD_GRACE_MIN", raising=False)
    yield tmp_path
    set_engine_for_test(None)


START = dt.datetime(2030, 1, 1, 10, 0, tzinfo=dt.timezone.utc)


def _mk_job(*, topic="Встреча", status="scheduled", source="zoom",
            start_at=START, fail_reason=None, parent_job_id=None, mid="111"):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = Job(topic=topic, status=status, source=source,
                  created_by="planer", start_at=start_at,
                  zoom_meeting_id=mid, fail_reason=fail_reason,
                  parent_job_id=parent_job_id)
        s.add(job)
        s.commit()
        return job.id


def test_room_hold_grace_min_default_and_override(env, monkeypatch):
    from mnema.core.room_hold import room_hold_grace_min
    assert room_hold_grace_min() == 15.0
    monkeypatch.setenv("ROOM_HOLD_GRACE_MIN", "0")
    assert room_hold_grace_min() == 0.0
    monkeypatch.setenv("ROOM_HOLD_GRACE_MIN", "abc")
    assert room_hold_grace_min() == 15.0


def test_next_room_meeting_returns_nearest_same_room_planned(env):
    from mnema.core.room_hold import next_room_meeting
    current = _mk_job(topic="Первая")
    _mk_job(topic="Другая комната", mid="222",
            start_at=START + dt.timedelta(minutes=20))
    second = _mk_job(topic="Вторая",
                     start_at=START + dt.timedelta(minutes=30))
    _mk_job(topic="Третья",
            start_at=START + dt.timedelta(minutes=60))
    got = next_room_meeting(current)
    assert got is not None
    assert got["id"] == second
    assert got["start_at"] == START + dt.timedelta(minutes=30)


def test_next_room_meeting_accepts_room_busy_and_ignores_noise(env):
    from mnema.core.room_hold import next_room_meeting
    current = _mk_job(topic="Текущая")
    _mk_job(topic="Отменена", status="cancelled",
            start_at=START + dt.timedelta(minutes=10))
    _mk_job(topic="Другая ошибка", status="failed",
            fail_reason="join_timeout",
            start_at=START + dt.timedelta(minutes=15))
    _mk_job(topic="Дитя сплита", status="failed", fail_reason="room_busy",
            source="split", parent_job_id=current,
            start_at=START + dt.timedelta(minutes=20))
    busy = _mk_job(topic="Занятая комната", status="failed",
                   fail_reason="room_busy",
                   start_at=START + dt.timedelta(minutes=30))
    got = next_room_meeting(current)
    assert got is not None
    assert got["id"] == busy


def test_next_room_meeting_includes_late_start_within_grace(env):
    """Встреча уже началась по плану (failed(room_busy) 5 мин назад),
    но хост опаздывает — боту ещё нужно её удерживать."""
    from mnema.core.room_hold import next_room_meeting
    current = _mk_job(topic="Текущая",
                      start_at=START - dt.timedelta(minutes=30))
    late = _mk_job(topic="Опаздывает", status="failed",
                   fail_reason="room_busy",
                   start_at=START)
    got = next_room_meeting(
        current, now=START + dt.timedelta(minutes=5))
    assert got is not None
    assert got["id"] == late


def test_next_room_meeting_skips_stale_past_beyond_grace(env):
    from mnema.core.room_hold import next_room_meeting
    current = _mk_job(topic="Текущая",
                      start_at=START - dt.timedelta(minutes=30))
    _mk_job(topic="Старая", status="failed", fail_reason="room_busy",
            start_at=START)
    assert next_room_meeting(
        current, now=START + dt.timedelta(minutes=20)) is None


def test_next_room_meeting_grace_zero_disables(env, monkeypatch):
    from mnema.core.room_hold import next_room_meeting
    current = _mk_job(topic="Текущая")
    _mk_job(topic="Вторая", start_at=START + dt.timedelta(minutes=30))
    monkeypatch.setenv("ROOM_HOLD_GRACE_MIN", "0")
    assert next_room_meeting(current) is None


def test_next_room_meeting_skips_same_start_and_requires_meeting_id(env):
    from mnema.core.room_hold import next_room_meeting
    current = _mk_job(topic="Текущая")
    _mk_job(topic="Дубль старта", start_at=START)
    assert next_room_meeting(current) is None
    no_mid = _mk_job(topic="Без комнаты", mid=None)
    _mk_job(topic="Вторая", mid=None,
            start_at=START + dt.timedelta(minutes=30))
    assert next_room_meeting(no_mid) is None


def test_relaunch_requeues_next_room_busy_and_pushes_launch(env, monkeypatch):
    """End meeting for all: после /finished следующая встреча комнаты,
    погашенная room_busy на prejoin, возвращается в запуск."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    from sqlalchemy import select

    pushes = []
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    now = dt.datetime.now(dt.timezone.utc)
    current = _mk_job(topic="Текущая", status="processing",
                      start_at=now - dt.timedelta(minutes=30))
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=now - dt.timedelta(minutes=1))
    got = relaunch_room_busy_after_finished(
        current, now=now, end_reason="meeting_ended")
    assert got == second
    with get_session() as s:
        job = s.get(Job, second)
        assert job.status == "launching"
        assert job.fail_reason is None and job.error is None
        evs = list(s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == second)).all())
    assert any(e.event == "room_busy_retry" and "meeting_ended" in (e.detail or "")
               for e in evs)
    assert [k for (k, _) in pushes] == [jobs_launch.LAUNCH_QUEUE_KEY]


def test_relaunch_skips_next_room_busy_outside_window(env, monkeypatch):
    """Старая failed(room_busy) вне grace не перезапускается (её заберёт split)."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.core.room_hold import relaunch_room_busy_after_finished

    current = _mk_job(topic="Текущая", status="processing")
    old = _mk_job(topic="Старая", status="failed", fail_reason="room_busy",
                  start_at=START + dt.timedelta(minutes=30))
    got = relaunch_room_busy_after_finished(
        current, now=START + dt.timedelta(minutes=50))
    assert got is None
    with get_session() as s:
        assert s.get(Job, old).status == "failed"
        assert s.get(Job, old).fail_reason == "room_busy"


def test_relaunch_ignores_other_room_and_other_failure(env, monkeypatch):
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    current = _mk_job(topic="Текущая", status="processing")
    _mk_job(topic="Другая комната", status="failed", fail_reason="room_busy",
            mid="222", start_at=START + dt.timedelta(minutes=30))
    _mk_job(topic="Другая ошибка", status="failed",
            fail_reason="waiting_room_stuck",
            start_at=START + dt.timedelta(minutes=30))
    got = relaunch_room_busy_after_finished(
        current, now=START + dt.timedelta(minutes=32))
    assert got is None


def test_relaunch_disabled_when_grace_zero(env, monkeypatch):
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    current = _mk_job(topic="Текущая", status="processing")
    _mk_job(topic="Вторая", status="failed", fail_reason="room_busy",
            start_at=START + dt.timedelta(minutes=30))
    monkeypatch.setenv("ROOM_HOLD_GRACE_MIN", "0")
    assert relaunch_room_busy_after_finished(
        current, now=START + dt.timedelta(minutes=32)) is None


def test_relaunch_prefers_upcoming_over_stale(env, monkeypatch):
    """Из нескольких погашенных room_busy берём ближайшую к текущему моменту:
    ещё не начавшаяся (prejoin уже погасили, встреча вот-вот начнётся)
    важнее просроченной."""
    from mnema.core import jobs_launch
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    pushes = []
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    now = dt.datetime.now(dt.timezone.utc)
    current = _mk_job(topic="Текущая", status="processing",
                      start_at=now - dt.timedelta(hours=2))
    stale = _mk_job(topic="Просроченная", status="failed",
                    fail_reason="room_busy",
                    start_at=now - dt.timedelta(minutes=10))
    upcoming = _mk_job(topic="Скоро", status="failed",
                       fail_reason="room_busy",
                       start_at=now + dt.timedelta(minutes=5))
    got = relaunch_room_busy_after_finished(current, now=now)
    assert got == upcoming
    assert got != stale


def test_relaunch_picks_latest_stale_candidate(env, monkeypatch):
    """Просроченные погашенные встречи: берём последнюю (ближайшую к now) —
    именно её хост может вот-вот запустить в освободившейся комнате."""
    from mnema.core import jobs_launch
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    pushes = []
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    now = dt.datetime.now(dt.timezone.utc)
    current = _mk_job(topic="Текущая", status="processing",
                      start_at=now - dt.timedelta(hours=2))
    _mk_job(topic="Старая", status="failed", fail_reason="room_busy",
            start_at=now - dt.timedelta(minutes=12))
    latest = _mk_job(topic="Свежая", status="failed", fail_reason="room_busy",
                     start_at=now - dt.timedelta(minutes=3))
    got = relaunch_room_busy_after_finished(current, now=now)
    assert got == latest


def test_relaunch_include_stale_covers_slot_overrun(env, monkeypatch):
    """Затянувшаяся запись перекрыла слот следующей встречи надолго:
    /finished (include_stale) возвращает её в запуск, хотя окно grace
    (now - 15 мин) такой слот уже не покрывает."""
    from mnema.core import jobs_launch
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    pushes = []
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    now = dt.datetime.now(dt.timezone.utc)
    current = _mk_job(topic="Текущая", status="processing",
                      start_at=now - dt.timedelta(minutes=70))
    stale = _mk_job(topic="Перекрытая", status="failed",
                    fail_reason="room_busy",
                    start_at=now - dt.timedelta(minutes=40))
    assert relaunch_room_busy_after_finished(current, now=now) is None
    assert relaunch_room_busy_after_finished(
        current, now=now, include_stale=True) == stale


def test_relaunch_include_stale_requires_after_anchor(env, monkeypatch):
    """Встречи, запланированные раньше текущей, не перезапускаются даже
    с include_stale: это не «следующая встреча комнаты»."""
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    now = dt.datetime.now(dt.timezone.utc)
    current = _mk_job(topic="Текущая", status="processing",
                      start_at=now - dt.timedelta(minutes=30))
    _mk_job(topic="До текущей", status="failed", fail_reason="room_busy",
            start_at=now - dt.timedelta(minutes=40))
    assert relaunch_room_busy_after_finished(
        current, now=now, include_stale=True) is None


def test_relaunch_include_stale_skips_slot_beyond_launch_max_late(env, monkeypatch):
    """Слот старше LAUNCH_MAX_LATE_MIN не релончим: schedule_job_for перевёл бы
    его в failed(launch_missed) с лишним письмом — оставляем room_busy split'у."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent
    from mnema.core.room_hold import relaunch_room_busy_after_finished
    from sqlalchemy import select

    monkeypatch.delenv("LAUNCH_MAX_LATE_MIN", raising=False)
    pushes = []
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    now = dt.datetime.now(dt.timezone.utc)
    current = _mk_job(topic="Текущая", status="processing",
                      start_at=now - dt.timedelta(minutes=120))
    stale = _mk_job(topic="Просроченная", status="failed",
                    fail_reason="room_busy",
                    start_at=now - dt.timedelta(minutes=90))
    got = relaunch_room_busy_after_finished(
        current, now=now, include_stale=True)
    assert got is None
    assert pushes == []
    with get_session() as s:
        job = s.get(Job, stale)
        assert job.status == "failed"
        assert job.fail_reason == "room_busy"
        evs = list(s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == stale)).all())
    assert not any(e.event == "room_busy_retry" for e in evs)


def test_relaunch_include_stale_allows_slot_within_launch_max_late(env, monkeypatch):
    from mnema.core import jobs_launch
    from mnema.core.room_hold import relaunch_room_busy_after_finished

    monkeypatch.setenv("LAUNCH_MAX_LATE_MIN", "120")
    pushes = []
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    now = dt.datetime.now(dt.timezone.utc)
    current = _mk_job(topic="Текущая", status="processing",
                      start_at=now - dt.timedelta(minutes=180))
    stale = _mk_job(topic="Перекрытая", status="failed",
                    fail_reason="room_busy",
                    start_at=now - dt.timedelta(minutes=90))
    got = relaunch_room_busy_after_finished(
        current, now=now, include_stale=True)
    assert got == stale
    assert len(pushes) == 1


def test_transition_expected_from_refuses_demoting_launching(env):
    """expected_from закрывает гонку релонча: job, уже ушедший в launching,
    нельзя повторно перевести в scheduled общим матричным переходом."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.core.pipeline import TransitionRace, transition

    jid = _mk_job(topic="Уже запущена", status="launching")
    with pytest.raises(TransitionRace):
        transition(jid, "scheduled", notify=False, expected_from="failed")
    with get_session() as s:
        assert s.get(Job, jid).status == "launching"
