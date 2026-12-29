"""Разделение записи по плану/расписанию внешних встреч.

Проверяется приоритет плановых start_at над LLM, темы из названий
запланированных встреч и переиспользование уже созданных Job'ов вместо
новых source=split дублей (вторые/третьи встречи в той же комнате).
"""
import os

os.environ.setdefault("DATA_DIR", "/tmp/test-split-schedule-data")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-split-schedule-archive")
os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

import datetime as dt  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import create_engine, func, select, StaticPool  # noqa: E402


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
    for var in ("SPLIT_MEETINGS", "SPLIT_MIN_MINUTES", "SPLIT_MIN_CONFIDENCE",
                "SPLIT_BY_SCHEDULE", "SPLIT_SILENCE_GAP_S"):
        monkeypatch.delenv(var, raising=False)
    import mnema.core.queue as q
    monkeypatch.setattr(q, "_queues", {}, raising=False)
    monkeypatch.setattr(q, "get_queue", lambda name: (None, "direct"))
    yield tmp_path
    set_engine_for_test(None)


START = dt.datetime(2026, 10, 8, 10, 0, tzinfo=dt.timezone.utc)


def _mk_job(*, topic="Встреча", status="processing", source="zoom",
            created_by="mail", start_at=START, started_ts=None,
            end_at=None, mid="111", fail_reason=None, parent_job_id=None,
            ics_uid=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = Job(topic=topic, status=status, source=source,
                  created_by=created_by, start_at=start_at,
                  started_ts=started_ts, end_at=end_at,
                  zoom_meeting_id=mid, fail_reason=fail_reason,
                  parent_job_id=parent_job_id, ics_uid=ics_uid)
        s.add(job)
        s.commit()
        return job.id


def _mk_segments(job_id, *, count=60, step=120.0, gaps=()):
    """Реплики по step секунд; gaps — точки, вокруг которых оставлена пауза."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    gap_list = sorted(gaps)
    with get_session() as s:
        for i in range(count):
            t0 = i * step
            t1 = t0 + step * 0.8
            for g in gap_list:
                if t0 < g < t1:
                    t1 = g - 10.0
                    break
            if t1 <= t0:
                continue
            s.add(Segment(job_id=job_id, t_start=t0, t_end=t1,
                          text="рабочая реплика", speaker_id="S0",
                          diar_label="S0", speaker_source="voiceprint"))
        s.commit()


def _count_jobs():
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        return s.scalar(select(func.count()).select_from(Job))


def _stub_no_llm(monkeypatch):
    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "misconfigured"}})


# ------------------------------------------------------------ refine_planned_boundaries
def test_refine_planned_boundaries_matches_llm_candidate_and_keeps_plan_topic():
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1000.0})(),
            type("S", (), {"t_start": 1000.0, "t_end": 1900.0})(),
            type("S", (), {"t_start": 1960.0, "t_end": 2200.0})()]
    planned = [{"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
                "planned_job_id": 7}]
    # переработка: фактическая граница сместилась на +160 с (в паузу 1900..1960)
    cands = [{"t": 1940.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert out[0]["t"] == 1960.0
    assert out[0]["topic_after"] == "Вторая"
    assert out[0]["planned_job_id"] == 7
    # confidence уточнённой границы — кандидата (>= cutoff), не 1.0:
    # качество уточнения должно быть видно в split_json
    assert out[0]["confidence"] == 0.9


def test_refine_planned_boundaries_falls_back_without_confident_candidate():
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1000.0})()]
    planned = [{"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
                "planned_job_id": 7}]
    # кандидат ниже порога и слишком далеко — плановая граница остаётся
    cands = [{"t": 1810.0, "confidence": 0.3, "topic_after": "Из LLM"},
             {"t": 9000.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert out[0]["t"] == 1800.0
    assert out[0]["topic_after"] == "Вторая"


def test_refine_planned_boundaries_does_not_reuse_candidate():
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1800.0})(),
            type("S", (), {"t_start": 1840.0, "t_end": 5000.0})()]
    planned = [
        {"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
         "planned_job_id": 7},
        {"t": 2400.0, "confidence": 1.0, "topic_after": "Третья",
         "planned_job_id": 8},
    ]
    cands = [{"t": 1810.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert out[0]["t"] == 1840.0
    assert out[1]["t"] == 2400.0


def test_refine_planned_boundaries_ignores_subthreshold_candidate_before_match():
    """Кандидат ниже порога не сдвигает индексы уверенного кандидата.

    Регрессия: отфильтрованный usable индексировался исходным id кандидата —
    IndexError или чужое время, если низкоуверенный кандидат идёт первым."""
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1000.0})(),
            type("S", (), {"t_start": 1000.0, "t_end": 1900.0})(),
            type("S", (), {"t_start": 1960.0, "t_end": 2200.0})()]
    planned = [{"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
                "planned_job_id": 7}]
    cands = [{"t": 300.0, "confidence": 0.2, "topic_after": "Мусор"},
             {"t": 1940.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert out[0]["t"] == 1960.0


def test_refine_planned_boundaries_does_not_cross_next_planned_boundary():
    """Кандидат, уехавший за следующую плановую границу, отбрасывается:
    темы и planned_job_id остаются у своих частей."""
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1800.0})(),
            type("S", (), {"t_start": 1840.0, "t_end": 3600.0})(),
            type("S", (), {"t_start": 3640.0, "t_end": 5000.0})()]
    planned = [
        {"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
         "planned_job_id": 7},
        {"t": 3600.0, "confidence": 1.0, "topic_after": "Третья",
         "planned_job_id": 8},
    ]
    # 3620 забирает ближайшую плановую 3600, 3700 остаётся первой границе,
    # но после snap это 3640 — за следующей плановой, применять нельзя.
    cands = [{"t": 3620.0, "confidence": 0.9, "topic_after": "Из LLM"},
             {"t": 3700.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert [b["t"] for b in out] == [1800.0, 3640.0]
    assert [b["topic_after"] for b in out] == ["Вторая", "Третья"]
    assert [b["planned_job_id"] for b in out] == [7, 8]


def test_refine_planned_boundaries_rejects_candidate_before_min_tail():
    """Слишком ранний кандидат (< MIN_TAIL_S) не создаёт крошечную часть."""
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 5000.0})()]
    planned = [{"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
                "planned_job_id": 7}]
    cands = [{"t": 60.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert out[0]["t"] == 1800.0


def test_refine_planned_boundaries_keeps_order_and_planned_metadata():
    """Уточнение всех границ: строго возрастающий порядок, темы и job_id
    остаются привязаны к своим плановым частям."""
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1900.0})(),
            type("S", (), {"t_start": 1960.0, "t_end": 3700.0})(),
            type("S", (), {"t_start": 3760.0, "t_end": 5500.0})(),
            type("S", (), {"t_start": 5560.0, "t_end": 7200.0})()]
    planned = [
        {"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
         "planned_job_id": 7},
        {"t": 3600.0, "confidence": 1.0, "topic_after": "Третья",
         "planned_job_id": 8},
        {"t": 5400.0, "confidence": 1.0, "topic_after": "Четвёртая",
         "planned_job_id": 9},
    ]
    cands = [{"t": 1940.0, "confidence": 0.8, "topic_after": "Из LLM"},
             {"t": 3740.0, "confidence": 0.85, "topic_after": "Из LLM"},
             {"t": 5540.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert [b["t"] for b in out] == [1960.0, 3760.0, 5560.0]
    assert [b["topic_after"] for b in out] == [
        "Вторая", "Третья", "Четвёртая"]
    assert [b["planned_job_id"] for b in out] == [7, 8, 9]
    assert [b["confidence"] for b in out] == [0.8, 0.85, 0.9]


def test_refine_planned_boundaries_assigns_candidate_to_nearest_plan():
    """Пропущенная LLM граница не перетягивает кандидата соседней встречи."""
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1800.0})(),
            type("S", (), {"t_start": 1840.0, "t_end": 3600.0})(),
            type("S", (), {"t_start": 3640.0, "t_end": 5000.0})()]
    planned = [
        {"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
         "planned_job_id": 7},
        {"t": 3600.0, "confidence": 1.0, "topic_after": "Третья",
         "planned_job_id": 8},
    ]
    cands = [{"t": 3620.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    out = sp.refine_planned_boundaries(planned, cands, segs, 0.7)
    assert out[0]["t"] == 1800.0
    assert out[1]["t"] == 3640.0


# ------------------------------------------------------------ snap_planned_boundary
def test_snap_planned_boundary_keeps_time_inside_gap():
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 100.0})(),
            type("S", (), {"t_start": 140.0, "t_end": 300.0})()]
    assert sp.snap_planned_boundary(segs, 120.0) == 120.0


def test_snap_planned_boundary_moves_out_of_speech_to_near_gap():
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 100.0})(),
            type("S", (), {"t_start": 140.0, "t_end": 300.0})()]
    assert sp.snap_planned_boundary(segs, 50.0) == 140.0


def test_snap_planned_boundary_no_gap_keeps_planned_time():
    from mnema.core import split as sp
    segs = [type("S", (), {"t_start": 0.0, "t_end": 1000.0})()]
    assert sp.snap_planned_boundary(segs, 500.0) == 500.0


# ------------------------------------------------------------ planned_boundaries
def test_planned_boundaries_uses_record_start_anchor(env):
    """Граница считается от фактического начала записи, а не от start_at."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    started = START + dt.timedelta(minutes=5)
    parent = _mk_job(topic="Первая", started_ts=started)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30),
                     end_at=START + dt.timedelta(minutes=60))
    _mk_segments(parent, count=40, step=120.0, gaps=(1500.0,))
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    planned = sp.planned_boundaries(job, segs)
    assert len(planned) == 1
    assert planned[0]["t"] == 1500.0
    assert planned[0]["topic_after"] == "Вторая"
    assert planned[0]["planned_job_id"] == second


def test_planned_boundaries_skips_other_rooms_cancelled_and_children(env):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_job(topic="Другая комната", mid="222",
            start_at=START + dt.timedelta(minutes=30))
    _mk_job(topic="Отменена", status="cancelled",
            start_at=START + dt.timedelta(minutes=30))
    _mk_job(topic="Другая ошибка", status="failed", fail_reason="join_timeout",
            start_at=START + dt.timedelta(minutes=30))
    _mk_job(topic="Уже часть", status="processing", source="split",
            parent_job_id=parent, start_at=START + dt.timedelta(minutes=30))
    keep = _mk_job(topic="Вторая", status="scheduled",
                   start_at=START + dt.timedelta(minutes=30))
    _mk_segments(parent, count=40, step=120.0, gaps=(1800.0,))
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    planned = sp.planned_boundaries(job, segs)
    assert [b["planned_job_id"] for b in planned] == [keep]


def test_planned_boundaries_outside_recording_ignored(env):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_job(topic="Позже записи", start_at=START + dt.timedelta(hours=3))
    _mk_segments(parent, count=10, step=60.0)
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    assert sp.planned_boundaries(job, segs) == []


def test_planned_boundaries_dedupes_close_starts(env):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_job(topic="Вторая", status="scheduled",
            start_at=START + dt.timedelta(minutes=30))
    _mk_job(topic="Третья", status="scheduled",
            start_at=START + dt.timedelta(minutes=30, seconds=30))
    _mk_segments(parent, count=40, step=120.0)
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    assert len(sp.planned_boundaries(job, segs)) == 1


def test_planned_boundaries_kill_switch(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    monkeypatch.setenv("SPLIT_BY_SCHEDULE", "0")
    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_job(topic="Вторая", start_at=START + dt.timedelta(minutes=30))
    _mk_segments(parent, count=40, step=120.0)
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    assert sp.planned_boundaries(job, segs) == []


def test_planned_boundaries_accepts_retried_failed_job(env):
    """Перезапущенная после освобождения комнаты встреча могла снова упасть
    с другим fail_reason: её слот покрыт записью родителя — границу и тему
    из расписания не теряем (событие room_busy_retry)."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment, SessionEvent

    parent = _mk_job(topic="Первая", started_ts=START)
    retried = _mk_job(topic="Вторая", status="failed",
                      fail_reason="not_started",
                      start_at=START + dt.timedelta(minutes=30),
                      end_at=START + dt.timedelta(minutes=60))
    other = _mk_job(topic="Третья", status="failed",
                    fail_reason="join_timeout",
                    start_at=START + dt.timedelta(minutes=90),
                    end_at=START + dt.timedelta(minutes=120))
    with get_session() as s:
        s.add(SessionEvent(job_id=retried, event="room_busy_retry",
                           detail="комната освободилась после встречи"))
        s.commit()
    _mk_segments(parent, count=80, step=120.0, gaps=(1800.0, 5400.0))
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    planned = sp.planned_boundaries(job, segs)
    assert [b["planned_job_id"] for b in planned] == [retried]


@pytest.mark.parametrize("status", ["launching", "recording", "processing"])
def test_planned_boundaries_accepts_retried_active_job(env, status):
    """Ретрансляция /finished успевает перевести перезапущенную встречу в
    launching/recording до того, как split родителя отработал: её граница и
    тема всё равно должны остаться в плане."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment, SessionEvent

    parent = _mk_job(topic="Первая", started_ts=START)
    retried = _mk_job(topic="Вторая", status=status,
                      start_at=START + dt.timedelta(minutes=30),
                      end_at=START + dt.timedelta(minutes=60))
    with get_session() as s:
        s.add(SessionEvent(job_id=retried, event="room_busy_retry",
                           detail="комната освободилась после встречи"))
        s.commit()
    _mk_segments(parent, count=80, step=120.0, gaps=(1800.0,))
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    planned = sp.planned_boundaries(job, segs)
    assert [b["planned_job_id"] for b in planned] == [retried]


def test_planned_boundaries_excludes_retried_done_job(env):
    """Перезапуск успел записать встречу отдельно (done) — его не подменяем
    границей родителя, чтобы не создать дубль."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment, SessionEvent

    parent = _mk_job(topic="Первая", started_ts=START)
    retried = _mk_job(topic="Вторая", status="done",
                      start_at=START + dt.timedelta(minutes=30),
                      end_at=START + dt.timedelta(minutes=60))
    with get_session() as s:
        s.add(SessionEvent(job_id=retried, event="room_busy_retry",
                           detail="комната освободилась после встречи"))
        s.commit()
    _mk_segments(parent, count=80, step=120.0, gaps=(1800.0,))
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    assert sp.planned_boundaries(job, segs) == []


def test_split_job_keeps_boundary_for_retried_launching_job(env, monkeypatch):
    """Ретрансляция /finished уже перевела B в launching, но split A не должен
    терять её границу и тему; сам B остаётся независимым запуском."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent

    _stub_no_llm(monkeypatch)
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    retried = _mk_job(topic="Вторая", status="launching",
                      start_at=START + dt.timedelta(minutes=30),
                      end_at=START + dt.timedelta(minutes=60))
    with get_session() as s:
        s.add(SessionEvent(job_id=retried, event="room_busy_retry",
                           detail="комната освободилась после встречи"))
        s.commit()
    _mk_segments(parent, count=60, step=120.0, gaps=(1800.0,))

    kids = sp.split_job(parent)

    assert len(kids) == 1 and kids[0] != retried
    with get_session() as s:
        p = s.get(Job, parent)
        c = s.get(Job, kids[0])
        b = s.get(Job, retried)
        assert p.split_json["mode"] == "schedule"
        assert p.split_json["boundaries"][0]["topic_after"] == "Вторая"
        assert p.split_json["boundaries"][0]["planned_job_id"] == retried
        assert c.parent_job_id == parent and c.source == "split"
        assert c.topic == "Вторая"
        assert b.status == "launching" and b.parent_job_id is None


def test_should_try_split_allows_plan_without_llm(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    _stub_no_llm(monkeypatch)
    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_segments(parent, count=40, step=120.0)
    with get_session() as s:
        job = s.get(Job, parent)
        segs = list(s.scalars(select(Segment).where(Segment.job_id == parent)))
    planned = [{"t": 1800.0, "confidence": 1.0, "topic_after": "Вторая",
                "planned_job_id": 999}]
    assert sp.should_try_split(job, segs, planned) is None
    assert sp.should_try_split(job, segs) == "llm_not_configured"


# ------------------------------------------------------------ adoption race
def test_claim_child_falls_back_when_conditional_claim_lost():
    from mnema.core import split as sp
    from mnema.core.models import Job

    class _NoRows:
        rowcount = 0

    class _FakeSession:
        def __init__(self, planned):
            self.planned = planned
            self.added = []

        def get(self, model, pk):
            return self.planned

        def execute(self, statement, **kwargs):
            return _NoRows()

        def refresh(self, obj):
            pass

        def add(self, obj):
            self.added.append(obj)

        def flush(self):
            pass

    planned = Job(id=17, topic="Вторая", status="scheduled")
    child = sp._claim_child(
        _FakeSession(planned), 1,
        {"t": 1800.0, "planned_job_id": 17, "topic_after": "Вторая"},
        0, "Первая", START)
    assert child is not planned


# ------------------------------------------------------------ early gates
def test_split_disabled_does_not_query_plan(env, monkeypatch):
    from mnema.core import split as sp

    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_segments(parent, count=40, step=120.0)
    monkeypatch.setenv("SPLIT_MEETINGS", "0")
    monkeypatch.setattr(sp, "planned_boundaries",
                        lambda *a: pytest.fail("план не должен запрашиваться"))
    assert sp.split_job(parent) == []


def test_split_already_decided_does_not_query_plan(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job

    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_segments(parent, count=40, step=120.0)
    with get_session() as s:
        s.get(Job, parent).split_json = {"skipped": "no_boundaries_found"}
        s.commit()
    monkeypatch.setattr(sp, "planned_boundaries",
                        lambda *a: pytest.fail("план не должен запрашиваться"))
    assert sp.split_job(parent) == []


# ------------------------------------------------------------ split_job + reuse
def test_split_by_schedule_reuses_planned_jobs_and_titles(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    _stub_no_llm(monkeypatch)
    monkeypatch.setattr(sp, "_detect_with_budget",
                        lambda *a, **k: pytest.fail("LLM не должен вызываться"))
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30),
                     end_at=START + dt.timedelta(minutes=60),
                     ics_uid="uid-2")
    third = _mk_job(topic="Третья", status="scheduled",
                    start_at=START + dt.timedelta(minutes=60),
                    end_at=START + dt.timedelta(minutes=90),
                    ics_uid="uid-3")
    _mk_segments(parent, count=60, step=120.0, gaps=(1800.0, 3600.0))
    before = _count_jobs()

    kids = sp.split_job(parent)

    assert kids == [second, third]
    assert _count_jobs() == before
    with get_session() as s:
        p = s.get(Job, parent)
        c2 = s.get(Job, second)
        c3 = s.get(Job, third)
        assert p.split_json["mode"] == "schedule"
        assert p.split_json["children"] == [second, third]
        assert [b["topic_after"] for b in p.split_json["boundaries"]] == [
            "Вторая", "Третья"]
        assert [b["planned_job_id"] for b in p.split_json["boundaries"]] == [
            second, third]
        for c, topic in ((c2, "Вторая"), (c3, "Третья")):
            assert c.status == "processing"
            assert c.parent_job_id == parent
            assert c.source == "split"
            assert c.topic == topic
            assert c.fail_reason is None and c.error is None
            assert c.split_json["mode"] == "schedule"
        assert c2.ics_uid == "uid-2" and c3.ics_uid == "uid-3"
        assert c2.start_at < c3.start_at
        assert s.scalar(select(func.count()).select_from(Segment).where(
            Segment.job_id == parent)) > 0
        assert s.scalar(select(func.count()).select_from(Segment).where(
            Segment.job_id == second)) > 0
        assert s.scalar(select(func.count()).select_from(Segment).where(
            Segment.job_id == third)) > 0


def test_split_by_schedule_is_idempotent(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job

    _stub_no_llm(monkeypatch)
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30))
    _mk_segments(parent, count=40, step=120.0, gaps=(1800.0,))
    assert sp.split_job(parent) == [second]
    before = _count_jobs()
    assert sp.split_job(parent) == []
    assert _count_jobs() == before
    with get_session() as s:
        assert s.get(Job, parent).split_json["children"] == [second]


def test_split_by_schedule_refines_boundary_with_llm_overrun(env, monkeypatch):
    """План 30 мин, но первая встреча переработала: LLM видит кандидата
    позже планового start_at — режем по фактической границе (пауза 2400)."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job

    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "configured"}})
    calls = {}

    def fake_detect(transcript, topic, duration_s, planned=None):
        calls["planned"] = planned
        return [{"t": 2388.0, "confidence": 0.9, "topic_after": "Из LLM"}]
    monkeypatch.setattr(sp, "_detect_with_budget", fake_detect)
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30),
                     end_at=START + dt.timedelta(minutes=60))
    _mk_segments(parent, count=60, step=120.0)

    kids = sp.split_job(parent)

    assert kids == [second]
    assert len(calls["planned"]) == 1
    assert calls["planned"][0]["t"] == 1800.0
    assert calls["planned"][0]["topic_after"] == "Вторая"
    assert calls["planned"][0]["planned_job_id"] == second
    with get_session() as s:
        p = s.get(Job, parent)
        b = p.split_json["boundaries"][0]
        assert p.split_json["mode"] == "schedule"
        assert b["t"] == 2400.0          # 13:10 в шкале записи, не плановые 13:00
        assert b["topic_after"] == "Вторая"
        assert b["planned_job_id"] == second
        c = s.get(Job, second)
        assert c.status == "processing" and c.parent_job_id == parent


def test_split_by_schedule_llm_error_falls_back_to_plan(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent

    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "configured"}})

    def boom(*a, **k):
        raise RuntimeError("llm down")
    monkeypatch.setattr(sp, "_detect_with_budget", boom)
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30))
    _mk_segments(parent, count=60, step=120.0)

    assert sp.split_job(parent) == [second]
    with get_session() as s:
        p = s.get(Job, parent)
        assert p.split_json["boundaries"][0]["t"] == 1800.0
        assert p.split_json["mode"] == "schedule"
        evs = [e.event for e in s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == parent)).all()]
    assert "split_llm_fallback" in evs


def test_split_by_schedule_refine_skips_subthreshold_candidate(env, monkeypatch):
    """Низкоуверенный кандидат перед уверенным не ломает уточнение (регрессия
    индексации usable) — режем по уверенному кандидату, confidence видна."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job

    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "configured"}})
    monkeypatch.setattr(sp, "_detect_with_budget",
                        lambda *a, **k: [
                            {"t": 300.0, "confidence": 0.2,
                             "topic_after": "Мусор"},
                            {"t": 2388.0, "confidence": 0.9,
                             "topic_after": "Из LLM"}])
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30),
                     end_at=START + dt.timedelta(minutes=60))
    _mk_segments(parent, count=60, step=120.0)

    assert sp.split_job(parent) == [second]
    with get_session() as s:
        b = s.get(Job, parent).split_json["boundaries"][0]
        assert b["t"] == 2400.0
        assert b["confidence"] == 0.9
        assert b["planned_job_id"] == second
        assert s.get(Job, second).parent_job_id == parent


def test_split_by_schedule_refine_error_falls_back_to_plan(env, monkeypatch):
    """Сбой refine_planned_boundaries тоже даёт fallback на расписание."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent

    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "configured"}})
    monkeypatch.setattr(sp, "_detect_with_budget",
                        lambda *a, **k: [{"t": 1810.0, "confidence": 0.9,
                                          "topic_after": "Из LLM"}])

    def boom(*a, **k):
        raise RuntimeError("refine down")
    monkeypatch.setattr(sp, "refine_planned_boundaries", boom)
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30))
    _mk_segments(parent, count=60, step=120.0)

    assert sp.split_job(parent) == [second]
    with get_session() as s:
        p = s.get(Job, parent)
        assert p.split_json["boundaries"][0]["t"] == 1800.0
        assert p.split_json["mode"] == "schedule"
        evs = [e.event for e in s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == parent)).all()]
    assert "split_llm_fallback" in evs


def test_split_falls_back_to_llm_without_planned_parts(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job

    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "configured"}})
    monkeypatch.setattr(sp, "_detect_with_budget",
                        lambda *a, **k: [{"t": 1800.0, "confidence": 0.95,
                                          "topic_after": "Из LLM"}])
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    _mk_segments(parent, count=40, step=120.0, gaps=(1800.0,))
    kids = sp.split_job(parent)
    assert len(kids) == 1
    with get_session() as s:
        child = s.get(Job, kids[0])
        assert child.topic == "Из LLM"
        assert s.get(Job, parent).split_json["mode"] == "llm"


def test_split_migrates_pending_review_to_child(env, monkeypatch):
    """Уточнение кластера, чьи сегменты ушли в потомка, переезжает вместе с
    ними — иначе /reviews показывает пустые «Эталонные фрагменты» без аудио."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment

    _stub_no_llm(monkeypatch)
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30))
    _mk_segments(parent, count=60, step=120.0, gaps=(1800.0,))
    label = "SPEAKER_04-p30911"
    with get_session() as s:
        seg = s.scalars(select(Segment).where(
            Segment.job_id == parent, Segment.t_start == 1800.0)).first()
        seg.speaker_id = label
        s.add(ReviewRequest(job_id=parent, cluster_label=label,
                            similarity=0.33))
        s.commit()

    assert sp.split_job(parent) == [second]

    with get_session() as s:
        rvs = list(s.scalars(select(ReviewRequest)).all())
        assert len(rvs) == 1
        assert rvs[0].job_id == second
        assert rvs[0].status == "pending"


def test_split_copies_pending_review_when_cluster_spans_parts(env, monkeypatch):
    """Кластер с сегментами в обеих частях спрашивается в каждой части:
    у родителя заявка остаётся, в потомка добавляется pending-копия."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment

    _stub_no_llm(monkeypatch)
    import mnema.core.export as export
    monkeypatch.setattr(export, "export_recording", lambda job_id: True)

    parent = _mk_job(topic="Первая", started_ts=START)
    second = _mk_job(topic="Вторая", status="failed",
                     fail_reason="room_busy",
                     start_at=START + dt.timedelta(minutes=30))
    _mk_segments(parent, count=60, step=120.0, gaps=(1800.0,))
    label = "SPEAKER_07"
    with get_session() as s:
        for t in (0.0, 1800.0):
            seg = s.scalars(select(Segment).where(
                Segment.job_id == parent,
                Segment.t_start == t)).first()
            seg.speaker_id = label
        s.add(ReviewRequest(job_id=parent, cluster_label=label,
                            similarity=0.42))
        s.commit()

    assert sp.split_job(parent) == [second]

    with get_session() as s:
        rows = list(s.scalars(select(ReviewRequest).where(
            ReviewRequest.cluster_label == label)).all())
    assert {r.job_id for r in rows} == {parent, second}
    assert all(r.status == "pending" and r.similarity == 0.42 for r in rows)


def test_repair_orphan_reviews_moves_legacy_pending_and_resumes_parent(env):
    """Легаси-заявка на родителе без сегментов (split до миграции)
    переносится в потомка, а родитель с готовым llm_done уходит в done."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment, SessionEvent

    parent = _mk_job(topic="Первая", status="awaiting_review",
                     started_ts=START)
    child = _mk_job(topic="Вторая", status="done")
    with get_session() as s:
        s.get(Job, child).parent_job_id = parent
        s.add(Segment(job_id=child, t_start=0.0, t_end=5.0, text="x",
                      speaker_id="SPK-p1", diar_label="SPK-p1"))
        s.add(ReviewRequest(job_id=parent, cluster_label="SPK-p1",
                            similarity=0.4))
        s.add(SessionEvent(job_id=parent, event="llm_done",
                           detail="модель: test"))
        s.commit()

    assert sp.repair_orphan_reviews() == 1

    with get_session() as s:
        rv = s.scalars(select(ReviewRequest)).one()
        assert rv.job_id == child and rv.status == "pending"
        assert s.get(Job, parent).status == "done"
