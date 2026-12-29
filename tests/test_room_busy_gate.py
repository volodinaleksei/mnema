"""Gate комнаты: новая встреча НЕ заходит в Zoom-ID, где уже идёт запись.

Занятость = существует другой job с тем же zoom_meeting_id в статусе
launching/recording. Запуск новой отложенной/сразу job гасится fail-ом
с fail_reason=room_busy.
"""
import datetime as dt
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


def _mk_job(mid, status, start_at=None, topic="t", created_by="api"):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic=topic, zoom_meeting_id=mid, status=status,
                start_at=start_at, created_by=created_by)
        s.add(j)
        s.commit()
        return j.id


class FakeRedis:
    def __init__(self):
        self.pushes = []

    @classmethod
    def from_url(cls, url, **kwargs):
        return cls._inst

    def lpush(self, key, payload):
        FakeRedis._inst.pushes.append((key, payload))


@pytest.fixture()
def fake_redis(monkeypatch):
    FakeRedis._inst = FakeRedis()
    monkeypatch.setattr("redis.Redis", FakeRedis)
    return FakeRedis._inst


def test_find_room_busy_detects_recording_same_room(db):
    from mnema.core import jobs_launch
    _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled")
    assert jobs_launch.find_room_busy(new_id) is not None


def test_find_room_busy_ignores_other_room(db):
    from mnema.core import jobs_launch
    _mk_job("111", "recording")
    other = _mk_job("222", "scheduled")
    assert jobs_launch.find_room_busy(other) is None


def test_find_room_busy_ignores_finished_room(db):
    from mnema.core import jobs_launch
    _mk_job("111", "done")
    _mk_job("111", "failed")
    _mk_job("111", "cancelled")
    new_id = _mk_job("111", "scheduled")
    assert jobs_launch.find_room_busy(new_id) is None


def test_find_room_busy_detects_launching(db):
    from mnema.core import jobs_launch
    _mk_job("111", "launching")
    new_id = _mk_job("111", "scheduled")
    busy = jobs_launch.find_room_busy(new_id)
    assert busy is not None and busy[1] == "launching"


def test_find_room_busy_ignores_itself(db):
    """Job в recording не считает сам себя занятым (свой же созвон)."""
    from mnema.core import jobs_launch
    jid = _mk_job("111", "recording")
    assert jobs_launch.find_room_busy(jid) is None


def test_find_room_busy_no_meeting_id(db):
    from mnema.core import jobs_launch
    jid = _mk_job(None, "scheduled")
    assert jobs_launch.find_room_busy(jid) is None


def test_fail_if_room_busy_marks_failed(db, fake_redis):
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled")
    assert jobs_launch.fail_if_room_busy(new_id) is True
    with get_session() as s:
        assert s.get(Job, new_id).status == "failed"
        assert s.get(Job, new_id).fail_reason == "room_busy"


def test_fail_if_room_busy_logs_overlap_on_recording_job(db, fake_redis):
    """В журнале идущей записи видно, что по расписанию началась следующая
    встреча этой комнаты, но запись продолжена (её разделит split)."""
    from sqlalchemy import select
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent

    busy_id = _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled",
                     start_at=dt.datetime(2026, 12, 29, 12, 0),
                     topic="Вторая встреча", created_by="mail")
    assert jobs_launch.fail_if_room_busy(new_id) is True
    with get_session() as s:
        evs = list(s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == busy_id,
            SessionEvent.event == "schedule_overlap")).all())
    assert len(evs) == 1
    assert f"#{new_id}" in evs[0].detail
    assert "Вторая встреча" in evs[0].detail
    assert "должна была начаться" in evs[0].detail
    assert "запись продолжена" in evs[0].detail


def test_fail_if_room_busy_no_overlap_event_for_non_planned_source(db, fake_redis):
    """Ручной/служебный room_busy не подменяется плановой границей и не
    засоряет журнал идущей записи."""
    from sqlalchemy import select
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent

    busy_id = _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled", created_by="operator")
    assert jobs_launch.fail_if_room_busy(new_id) is True
    with get_session() as s:
        evs = list(s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == busy_id,
            SessionEvent.event == "schedule_overlap")).all())
    assert evs == []


def test_log_schedule_overlap_dedupes_same_job_pair(db):
    from sqlalchemy import select
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent

    busy_id = _mk_job("111", "recording")
    new_id = _mk_job("111", "failed",
                     start_at=dt.datetime(2026, 12, 29, 12, 0),
                     topic="Вторая встреча", created_by="mail")
    with get_session() as s:
        j = s.get(Job, new_id)
        j.fail_reason = "room_busy"
        s.commit()
    jobs_launch._log_schedule_overlap(busy_id, "recording", new_id)
    jobs_launch._log_schedule_overlap(busy_id, "recording", new_id)
    with get_session() as s:
        evs = list(s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == busy_id,
            SessionEvent.event == "schedule_overlap")).all())
    assert len(evs) == 1


def test_fail_if_room_busy_no_overlap_event_for_launching_job(db, fake_redis):
    from sqlalchemy import select
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent

    busy_id = _mk_job("111", "launching")
    new_id = _mk_job("111", "scheduled")
    assert jobs_launch.fail_if_room_busy(new_id) is True
    with get_session() as s:
        evs = list(s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == busy_id,
            SessionEvent.event == "schedule_overlap")).all())
    assert evs == []


def test_fail_if_room_busy_free_room_noop(db, fake_redis):
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job
    new_id = _mk_job("222", "scheduled")
    assert jobs_launch.fail_if_room_busy(new_id) is False
    with get_session() as s:
        assert s.get(Job, new_id).status == "scheduled"


def test_fail_if_room_busy_swallows_db_error(db, fake_redis, monkeypatch):
    """Сбой БД при переходе в failed: исключение не роняет scheduler,
    но запуск всё равно гасится (True, без push)."""
    from mnema.core import jobs_launch

    def boom(*a, **k):
        raise RuntimeError("BDD nedostupna")

    monkeypatch.setattr("mnema.core.pipeline.transition", boom)
    _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled")
    assert jobs_launch.fail_if_room_busy(new_id) is True
    assert [k for (k, _) in fake_redis.pushes] == []


def test_fail_if_room_busy_kill_switch_off(db, fake_redis, monkeypatch):
    monkeypatch.setenv("ROOM_BUSY_GATE", "0")
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled")
    assert jobs_launch.fail_if_room_busy(new_id) is False
    with get_session() as s:
        assert s.get(Job, new_id).status == "scheduled"


def test_enqueue_launch_immediate_blocked_when_busy(db, fake_redis):
    """Просроченный старт: комната занята -> НЕ push, job failed."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled")
    ok = jobs_launch.enqueue_launch(
        new_id, dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1))
    assert ok is False
    assert [k for (k, _) in fake_redis.pushes
            if k == jobs_launch.LAUNCH_QUEUE_KEY] == []
    with get_session() as s:
        assert s.get(Job, new_id).status == "failed"


def test_enqueue_launch_immediate_pushes_when_free(db, fake_redis):
    from mnema.core import jobs_launch
    new_id = _mk_job("222", "scheduled")
    ok = jobs_launch.enqueue_launch(
        new_id, dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1))
    assert ok is True
    assert len(fake_redis.pushes) == 1


def test_enqueue_launch_future_gate_runs_at_push(db, fake_redis, monkeypatch):
    """Отложенный старт: APScheduler в нужное время вызывает _push, который
    Снова проверяет комнату. Моделируем наступление времени: к моменту push
    комната занята -> не попадает в очередь и failed."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job

    scheduled = {}

    class FakeScheduler:
        def add_job(self, fn, **kw):
            scheduled["fn"] = fn
            scheduled["kw"] = kw

    monkeypatch.setattr("mnema.core.scheduler.get_scheduler", lambda: FakeScheduler())
    _mk_job("111", "recording")
    new_id = _mk_job("111", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
    ok = jobs_launch.enqueue_launch(new_id, run_at)
    assert ok is True
    # в момент планирования push ещё не был (отложенный)
    assert fake_redis.pushes == []
    # при наступлении времени вызывается _push (с kwargs как APScheduler) —
    # он гасит запуск
    scheduled["fn"](**scheduled["kw"].get("kwargs", {}))
    assert [k for (k, _) in fake_redis.pushes
            if k == jobs_launch.LAUNCH_QUEUE_KEY] == []
    with get_session() as s:
        assert s.get(Job, new_id).status == "failed"


def test_two_same_room_jobs_same_start_only_one_pushed(db, fake_redis):
    """Аудит 12.2026 (H6): две встречи одной комнаты с одинаковым стартом
    раньше обе проходили check-then-push gate (обе ещё scheduled) и оба
    payload'а летели в очередь. Теперь слот захватывается атомарным
    условным UPDATE: второй не пушится и фейлится room_busy."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job

    j1 = _mk_job("111", "scheduled")
    j2 = _mk_job("111", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.enqueue_launch(j1, run_at) is True
    assert jobs_launch.enqueue_launch(j2, run_at) is False
    pushes = [k for (k, _) in fake_redis.pushes
              if k == jobs_launch.LAUNCH_QUEUE_KEY]
    assert len(pushes) == 1
    with get_session() as s:
        assert s.get(Job, j1).status == "launching"
        assert s.get(Job, j2).status == "failed"
        assert s.get(Job, j2).fail_reason == "room_busy"


def test_claim_released_when_push_fails(db, fake_redis, monkeypatch):
    """Redis-blip на immediate-старте: слот освобождается (launching ->
    scheduled), retry планируется — встреча не теряется и не держит
    комнату «занятой» без payload'а в очереди."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job

    scheduled = {}

    class FakeScheduler:
        def add_job(self, fn, **kw):
            scheduled["fn"] = fn
            scheduled["kw"] = kw

    monkeypatch.setattr("mnema.core.scheduler.get_scheduler",
                        lambda: FakeScheduler())
    monkeypatch.setattr(jobs_launch, "_queue_push",
                        lambda key, payload: False)
    j1 = _mk_job("222", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.enqueue_launch(j1, run_at) is False
    with get_session() as s:
        assert s.get(Job, j1).status == "scheduled"  # слот освобождён
    assert scheduled.get("fn") is jobs_launch._push_launch


def test_drain_launch_claims_room_slot(db, fake_redis):
    """Две pending launch-команды одной комнаты: drain пушит только первую,
    вторая гасится с room_busy (тот же атомарный слот, что и в основном пути)."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job, PendingCommand
    from sqlalchemy import select

    j1 = _mk_job("333", "scheduled")
    j2 = _mk_job("333", "scheduled")
    with get_session() as s:
        s.add(PendingCommand(cmd="launch", job_id=j1))
        s.add(PendingCommand(cmd="launch", job_id=j2))
        s.commit()
    sent = jobs_launch.drain_pending_commands()
    assert sent == 1
    pushes = [k for (k, _) in fake_redis.pushes
              if k == jobs_launch.LAUNCH_QUEUE_KEY]
    assert len(pushes) == 1
    with get_session() as s:
        assert s.get(Job, j1).status == "launching"
        assert s.get(Job, j2).status == "failed"
        assert s.get(Job, j2).fail_reason == "room_busy"
        pcs = s.scalars(select(PendingCommand).order_by(
            PendingCommand.id)).all()
        assert [p.status for p in pcs] == ["pushed", "expired"]


def test_claim_kill_switch_allows_same_room(db, fake_redis, monkeypatch):
    """ROOM_BUSY_GATE=0 — проверка комнаты выключена (старая семантика):
    обе встречи одной комнаты пушатся; захват слота всё равно защищает
    от двойного пуша одного job."""
    from mnema.core import jobs_launch
    from mnema.core.db import get_session
    from mnema.core.models import Job

    monkeypatch.setenv("ROOM_BUSY_GATE", "0")
    j1 = _mk_job("444", "scheduled")
    j2 = _mk_job("444", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.enqueue_launch(j1, run_at) is True
    assert jobs_launch.enqueue_launch(j2, run_at) is True
    pushes = [k for (k, _) in fake_redis.pushes
              if k == jobs_launch.LAUNCH_QUEUE_KEY]
    assert len(pushes) == 2
    with get_session() as s:
        assert s.get(Job, j1).status == "launching"
        assert s.get(Job, j2).status == "launching"


def test_double_enqueue_same_job_pushes_once(db, fake_redis):
    """Защита от двойного пуша одного job: повторный enqueue после
    захвата слота не даёт второй payload (статус уже launching)."""
    from mnema.core import jobs_launch

    j1 = _mk_job("555", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.enqueue_launch(j1, run_at) is True
    assert jobs_launch.enqueue_launch(j1, run_at) is False
    pushes = [k for (k, _) in fake_redis.pushes
              if k == jobs_launch.LAUNCH_QUEUE_KEY]
    assert len(pushes) == 1


def _mk_cancelled_same_room(db, mid, seconds_ago, active=True):
    """Отменённая встреча комнаты с событием cancelled N секунд назад.

    active=True — встреча реально запускалась (есть status:launching):
    только такие отмены дают stop-grace. active=False — отмена scheduled
    (бота в комнате не было)."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent
    with get_session() as s:
        j = Job(topic="old", zoom_meeting_id=mid, status="cancelled")
        s.add(j)
        s.flush()
        if active:
            s.add(SessionEvent(
                job_id=j.id, event="status:launching",
                ts=dt.datetime.now(dt.timezone.utc) - dt.timedelta(
                    seconds=seconds_ago + 5)))
        s.add(SessionEvent(
            job_id=j.id, event="cancelled",
            ts=dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds_ago)))
        s.commit()
        return j.id


def test_stop_grace_defers_launch_after_recent_cancel(db, fake_redis,
                                                      monkeypatch):
    """Аудит 12.2026: cancel запущенной встречи -> web-bot ещё выходит из
    комнаты (stop не подтверждён). Встреча той же комнаты в окне STOP_GRACE_S
    откладывается, а не сажает второй Chromium в тот же созвон."""
    from mnema.core import jobs_launch

    _mk_cancelled_same_room(db, "777", seconds_ago=30)
    jid = _mk_job("777", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.enqueue_launch(jid, run_at) is False
    pushes = [k for (k, _) in fake_redis.pushes
              if k == jobs_launch.LAUNCH_QUEUE_KEY]
    assert pushes == [], "в grace-окне push не делается"
    from mnema.core.db import get_session
    from mnema.core.models import Job, PendingCommand
    with get_session() as s:
        assert s.get(Job, jid).status == "scheduled"


def test_stop_grace_expires_and_launches(db, fake_redis):
    """Grace истёк (отмена старше STOP_GRACE_S) — запуск проходит штатно."""
    from mnema.core import jobs_launch

    _mk_cancelled_same_room(db, "888",
                            seconds_ago=jobs_launch.STOP_GRACE_S + 10)
    jid = _mk_job("888", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.enqueue_launch(jid, run_at) is True
    pushes = [k for (k, _) in fake_redis.pushes
              if k == jobs_launch.LAUNCH_QUEUE_KEY]
    assert len(pushes) == 1


def test_stop_grace_ignores_other_rooms_and_old_cancels(db, fake_redis):
    """Другая комната и старые отмены не блокируют запуск."""
    from mnema.core import jobs_launch

    _mk_cancelled_same_room(db, "999",
                            seconds_ago=jobs_launch.STOP_GRACE_S + 5)
    _mk_cancelled_same_room(db, "777", seconds_ago=5)
    jid = _mk_job("999", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.enqueue_launch(jid, run_at) is True


def test_stop_grace_ignores_cancelled_scheduled_job(db, fake_redis):
    """Отмена ещё не запускавшейся (scheduled) встречи не создаёт grace:
    бот в комнату не заходил и выходить ему неоткуда."""
    from mnema.core import jobs_launch

    _mk_cancelled_same_room(db, "778", seconds_ago=5, active=False)
    jid = _mk_job("778", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    assert jobs_launch.room_stop_grace_remaining(jid) == 0
    assert jobs_launch.enqueue_launch(jid, run_at) is True
    pushes = [k for (k, _) in fake_redis.pushes
              if k == jobs_launch.LAUNCH_QUEUE_KEY]
    assert len(pushes) == 1


def test_stop_grace_does_not_pull_future_launch_earlier(
        db, fake_redis, monkeypatch):
    """Grace не должен перехватывать будущий run_at и пушить встречу через
    3 минуты: будущая встреча штатно идёт в планировщик на свой run_at."""
    from mnema.core import jobs_launch

    scheduled = {}

    class FakeScheduler:
        def add_job(self, fn, **kw):
            scheduled["fn"] = fn
            scheduled["kw"] = kw

    monkeypatch.setattr("mnema.core.scheduler.get_scheduler",
                        lambda: FakeScheduler())
    _mk_cancelled_same_room(db, "779", seconds_ago=30)
    jid = _mk_job("779", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
    assert jobs_launch.enqueue_launch(jid, run_at) is True
    assert scheduled["kw"]["run_date"] == run_at, "push остаётся на run_at"
    assert scheduled["kw"]["kwargs"]["run_at"] == run_at
    assert fake_redis.pushes == []


def test_push_grace_preserves_run_at(db, fake_redis, monkeypatch):
    """Отложенный grace push не теряет исходный run_at и не запускает
    встречу раньше него."""
    from mnema.core import jobs_launch

    scheduled = {}

    class FakeScheduler:
        def add_job(self, fn, **kw):
            scheduled["fn"] = fn
            scheduled["kw"] = kw

    monkeypatch.setattr("mnema.core.scheduler.get_scheduler",
                        lambda: FakeScheduler())
    _mk_cancelled_same_room(db, "780", seconds_ago=30)
    jid = _mk_job("780", "scheduled")
    run_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    jobs_launch._push_launch(jid, run_at, 5)
    assert fake_redis.pushes == []
    assert scheduled["kw"]["kwargs"]["run_at"] == run_at
    assert scheduled["kw"]["kwargs"]["remaining"] == 5
    now = dt.datetime.now(dt.timezone.utc)
    assert scheduled["kw"]["run_date"] > now
    assert scheduled["kw"]["run_date"] <= now + dt.timedelta(
        seconds=jobs_launch.STOP_GRACE_S + 5)


def test_cancel_job_launched_sets_grace_only_for_active(db):
    """Интеграционно: cancel_job запущенной (launching) встречи даёт grace,
    отмена scheduled — нет."""
    from mnema.core import jobs_launch
    from mnema.core.jobs_api import cancel_job
    from mnema.core.pipeline import transition

    old_active = _mk_job("781", "scheduled")
    transition(old_active, "launching", event="status:launching")
    cancel_job(old_active)
    new_id = _mk_job("781", "scheduled")
    assert jobs_launch.room_stop_grace_remaining(new_id) > 0

    old_sched = _mk_job("782", "scheduled")
    cancel_job(old_sched)
    new2 = _mk_job("782", "scheduled")
    assert jobs_launch.room_stop_grace_remaining(new2) == 0


def test_stop_grace_fail_closed_on_db_error(db, monkeypatch):
    """Аудит 12.2026: сбой БД при проверке grace — fail-closed (полный
    STOP_GRACE_S), а не 0: лучше отложить push, чем пустить второй агент
    в комнату, где stop отменённой встречи не подтверждён."""
    from mnema.core import jobs_launch

    def _boom(*a, **kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(jobs_launch, "get_session", _boom)
    jid = _mk_job("783", "scheduled")
    assert jobs_launch.room_stop_grace_remaining(jid) == jobs_launch.STOP_GRACE_S
