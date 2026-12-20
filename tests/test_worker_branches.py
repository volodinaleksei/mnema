"""Непокрытые ветки worker-конвейера (аудит 12.2026).

_classify / _fail_branch / _route_awaiting_review_if_unresolved /
_overlap_ratio_min из mnema/worker/tasks.py — детерминированная логика
обработки ошибок и маршрутизации, чинится без ffmpeg/ASR.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-wb.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ.setdefault("REVIEW_TIMEOUT_HOURS", "48")

from mnema.core.db import Base, get_session, set_engine_for_test  # noqa: E402
import mnema.core.models  # noqa: F401,E402  регистрация таблиц
from mnema.core.models import Job, ReviewRequest, SessionEvent  # noqa: E402

ENGINE = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                       connect_args={"check_same_thread": False})


def setup_module(module):
    Base.metadata.create_all(ENGINE)
    set_engine_for_test(ENGINE)


def teardown_module(module):
    set_engine_for_test(None)


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    # чистые таблицы на каждый тест: движок общий (быстро), данные нет.
    # Перепривязка обязательна: autouse-фикстура conftest сбрасывает глобальный
    # движок после каждого теста, и без неё второй тест этого модуля читал бы
    # файловую БД (старая схема → 'no such column' при любой новой колонке).
    set_engine_for_test(ENGINE)
    with ENGINE.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    yield
    set_engine_for_test(None)


def _mk_job(status="processing") -> int:
    with get_session() as s:
        j = Job(topic="T", status=status,
                start_at=dt.datetime.now(dt.timezone.utc))
        s.add(j)
        s.commit()
        return j.id


# --------------------------------------------------------------- _classify
def test_classify_split_error():
    from mnema.worker.tasks import _classify
    assert _classify(Exception("split failed badly")) == "split_error"


def test_classify_asr_error():
    from mnema.worker.tasks import _classify
    assert _classify(Exception("ASR returned garbage")) == "asr_error"
    assert _classify(Exception("transcription offline")) == "asr_error"


def test_classify_default_processing_error():
    from mnema.worker.tasks import _classify
    assert _classify(Exception("что-то ещё")) == "processing_error"
    assert _classify(Exception("")) == "processing_error"


# ------------------------------------------------------------ _fail_branch
def test_fail_branch_transitions_to_failed():
    from mnema.worker.tasks import _fail_branch
    from sqlalchemy import select
    jid = _mk_job("processing")
    _fail_branch(jid, Exception("ASR exploded"), "asr_error")
    with get_session() as s:
        job = s.get(Job, jid)
        assert job.status == "failed"
        assert job.fail_reason == "asr_error"
        assert "ASR exploded" in (job.error or "")
        ev = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid)).first()
        assert ev is not None and ev.event == "asr_error"


def test_fail_branch_noop_on_terminal_statuses():
    from mnema.worker.tasks import _fail_branch
    for status in ("failed", "done", "cancelled", "awaiting_llm",
                   "awaiting_review"):
        jid = _mk_job(status)
        _fail_branch(jid, Exception("late error"), "asr_error")
        with get_session() as s:
            job = s.get(Job, jid)
            assert job.status == status, status
            assert job.error is None


def test_fail_branch_noop_when_failed_not_allowed():
    # cancelled -> failed запрещён матрицей; функция не должна ронять job
    from mnema.worker.tasks import _fail_branch
    jid = _mk_job("cancelled")
    _fail_branch(jid, Exception("boom"), "asr_error")
    with get_session() as s:
        assert s.get(Job, jid).status == "cancelled"


def test_fail_branch_noop_on_missing_job():
    from mnema.worker.tasks import _fail_branch
    _fail_branch(10 ** 9, Exception("boom"), "asr_error")  # не кидает


# ------------------------------------ _route_awaiting_review_if_unresolved
def test_route_review_no_pending_returns_false():
    from mnema.worker.tasks import _route_awaiting_review_if_unresolved
    jid = _mk_job("processing")
    assert _route_awaiting_review_if_unresolved(jid) is False
    with get_session() as s:
        assert s.get(Job, jid).status == "processing"


def test_route_review_pending_moves_to_awaiting_review():
    from mnema.worker.tasks import _route_awaiting_review_if_unresolved
    jid = _mk_job("processing")
    with get_session() as s:
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_00",
                            status="pending"))
        s.commit()
    assert _route_awaiting_review_if_unresolved(jid) is True
    with get_session() as s:
        job = s.get(Job, jid)
        assert job.status == "awaiting_review"
        assert job.review_deadline is not None
        # колонка без timezone: сравниваем с наивным UTC
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        assert job.review_deadline > now
        # дедлайн ≈ REVIEW_TIMEOUT_HOURS (48) вперёд
        delta = job.review_deadline - now
        assert dt.timedelta(hours=47) < delta <= dt.timedelta(hours=48)


# -------------------------------------------------------- _overlap_ratio_min
def test_overlap_ratio_min_default_and_env():
    from mnema.worker.tasks import _overlap_ratio_min
    assert _overlap_ratio_min() == pytest.approx(0.7)


def test_orchestrate_fails_when_branch_not_enqueued(monkeypatch):
    """redis пропал между ветками: не запускать join с пустыми зависимостями."""
    from mnema.worker import tasks
    jid = _mk_job("processing")
    monkeypatch.setattr(tasks, "run_prep", lambda job_id: [])
    monkeypatch.setattr("mnema.core.queue.get_queue",
                        lambda name: (None, "rq"))
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="очеред"):
        tasks.run_orchestrate(jid)
    with get_session() as s:
        assert s.get(Job, jid).status == "failed"


def test_overlap_ratio_min_from_settings(monkeypatch):
    from mnema.worker.tasks import _overlap_ratio_min
    monkeypatch.setenv("OVERLAP_MIN_COVERAGE", "0.5")
    from mnema.core import settings as st
    st.clear_cache()
    try:
        assert _overlap_ratio_min() == pytest.approx(0.5)
        monkeypatch.setenv("OVERLAP_MIN_COVERAGE", "banana")
        st.clear_cache()
        assert _overlap_ratio_min() == pytest.approx(0.7)  # ValueError -> дефолт
    finally:
        st.clear_cache()


def test_supersede_all_empty_reviews_after_rediarization():
    from sqlalchemy import select
    from mnema.core.models import ReviewRequest, Segment
    from mnema.core.speaker_match import supersede_empty_reviews

    jid = _mk_job("awaiting_review")
    with get_session() as s:
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_00"))
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_01"))
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_01", t_start=0,
                      t_end=1, text="x"))
        s.commit()
    with get_session() as s:
        n = supersede_empty_reviews(s, jid, all_labels=True)
        s.commit()
    assert n == 1
    with get_session() as s:
        rows = {r.cluster_label: r.status for r in s.scalars(
            select(ReviewRequest).where(ReviewRequest.job_id == jid))}
    assert rows["SPEAKER_00"] == "superseded"
    assert rows["SPEAKER_01"] == "pending"


def test_bump_auto_confirmed_updates_attached_profile():
    from mnema.core.models import VoiceProfile
    from mnema.core.speaker_match import _bump_auto_confirmed

    with get_session() as s:
        v = VoiceProfile(employee_name="Ivan")
        s.add(v)
        s.commit()
        detached = v
        vid = v.id
    with get_session() as s:
        _bump_auto_confirmed(s, detached)
        s.commit()
    with get_session() as s:
        assert s.get(VoiceProfile, vid).match_stats["auto_confirmed"] == 1
