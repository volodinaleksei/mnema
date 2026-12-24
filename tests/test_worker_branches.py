"""Непокрытые ветки worker-конвейера (аудит 12.2026).

_fail_reason / _fail_branch / _route_awaiting_review_if_unresolved /
_overlap_ratio_min из mnema/worker/tasks.py — детерминированная логика
обработки ошибок и маршрутизации, чинится без ffmpeg/ASR.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine, select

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


# --------------------------------------------------------------- _fail_reason
def test_fail_reason_prefers_task_failure_code():
    from mnema.worker.tasks import TaskFailure, _fail_reason
    e = TaskFailure("silent_meeting", "VAD вернул 0 сегментов")
    assert _fail_reason(e, "processing_error") == "silent_meeting"


def test_fail_reason_fallback_is_branch_code_not_text():
    """Регресс job 86: причина больше не угадывается по подстрокам текста —
    message про ASR в ветке speaker не должен менять причину на asr_error."""
    from mnema.worker.tasks import _fail_reason
    assert _fail_reason(Exception("ASR exploded"), "speaker_error") == "speaker_error"
    assert _fail_reason(Exception("что-то ещё"), "processing_error") == "processing_error"
    assert _fail_reason(Exception(""), "processing_error") == "processing_error"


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


def test_fail_branch_task_failure_overrides_branch_code():
    """Тишина на VAD (TaskFailure silent_meeting), поднятая из ветки с
    fallback-кодом processing_error, обязана дать причину silent_meeting."""
    from mnema.worker.tasks import _fail_branch, TaskFailure
    jid = _mk_job("processing")
    _fail_branch(jid, TaskFailure("silent_meeting", "VAD вернул 0 сегментов"),
                 "processing_error")
    with get_session() as s:
        job = s.get(Job, jid)
        assert job.status == "failed"
        assert job.fail_reason == "silent_meeting"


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


def test_orchestrate_cancels_asr_when_speaker_enqueue_fails(monkeypatch):
    """Регресс аудита: asr уже в очереди, speaker не встал — job помечен
    failed, но сиротская asr-задача продолжала бы писать text/asr_json.
    Постановка asr должна отменяться (cancel) до перевода job в failed."""
    from mnema.worker import tasks
    jid = _mk_job("processing")
    monkeypatch.setattr(tasks, "run_prep", lambda job_id: [])
    monkeypatch.setattr("mnema.core.queue.get_queue",
                        lambda name: (None, "rq"))
    cancelled: list[str] = []

    class FakeRQJob:
        def __init__(self, func):
            self._func = func

        def cancel(self):
            cancelled.append(self._func)

    def fake_enqueue(name, func, *args, **kw):
        if name == "speaker":
            return None  # redis моргнул на второй постановке
        return FakeRQJob(func)

    monkeypatch.setattr("mnema.core.queue.enqueue_job", fake_enqueue)
    with pytest.raises(RuntimeError, match="очеред"):
        tasks.run_orchestrate(jid)
    assert "mnema.worker.tasks.run_asr_text" in cancelled
    with get_session() as s:
        assert s.get(Job, jid).status == "failed"


def test_orchestrate_cancels_speaker_when_asr_enqueue_fails(monkeypatch):
    """Симметричный случай: speaker встал, asr не встал — сиротский speaker
    тоже снимается (иначе гонялась бы диаризация для уже failed job)."""
    from mnema.worker import tasks
    jid = _mk_job("processing")
    monkeypatch.setattr(tasks, "run_prep", lambda job_id: [])
    monkeypatch.setattr("mnema.core.queue.get_queue",
                        lambda name: (None, "rq"))
    cancelled: list[str] = []

    class FakeRQJob:
        def __init__(self, func):
            self._func = func

        def cancel(self):
            cancelled.append(self._func)

    def fake_enqueue(name, func, *args, **kw):
        if name == "asr":
            return None  # redis моргнул на первой постановке
        return FakeRQJob(func)

    monkeypatch.setattr("mnema.core.queue.enqueue_job", fake_enqueue)
    with pytest.raises(RuntimeError, match="очеред"):
        tasks.run_orchestrate(jid)
    assert "mnema.worker.tasks.run_speaker_id" in cancelled
    with get_session() as s:
        assert s.get(Job, jid).status == "failed"


def test_orchestrate_enqueues_run_join_with_dedupe(monkeypatch):
    """run_join ставится с dedupe=True: повторный run_orchestrate (retry/
    sweeper) не должен плодить второй join поверх ожидания первого."""
    from mnema.worker import tasks
    jid = _mk_job("processing")
    monkeypatch.setattr(tasks, "run_prep", lambda job_id: [])
    monkeypatch.setattr("mnema.core.queue.get_queue",
                        lambda name: (None, "rq"))
    captured: list[tuple] = []

    def fake_enqueue(name, func, *args, **kw):
        captured.append((func, kw))
        return object()

    monkeypatch.setattr("mnema.core.queue.enqueue_job", fake_enqueue)
    tasks.run_orchestrate(jid)
    join_calls = [kw for f, kw in captured
                  if f == "mnema.worker.tasks.run_join"]
    assert len(join_calls) == 1
    assert join_calls[0].get("dedupe") is True


def test_asr_branch_skips_non_processing_job():
    """Статус-гард ветки: job уже failed/cancelled (отмена пришла во время
    постановки/обработки) — run_asr_text не пишет text и не шлёт asr_done."""
    from mnema.core.models import Segment
    from mnema.worker import tasks
    jid = _mk_job("cancelled")
    with get_session() as s:
        s.add(Segment(job_id=jid, t_start=0.0, t_end=1.0, text=""))
        s.commit()
    tasks.run_asr_text(jid)  # не бросает, ничего не пишет
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == jid)).first()
        assert seg.text == ""
        evs = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid)).all()
        assert all(e.event != "asr_done" for e in evs)


def test_speaker_branch_skips_cancelled_job(monkeypatch):
    """Статус-гард speaker-ветки: тяжёлую диаризацию для отменённой
    встречи не запускаем."""
    from mnema.core.models import Segment
    from mnema.worker import tasks
    jid = _mk_job("cancelled")
    with get_session() as s:
        s.add(Segment(job_id=jid, t_start=0.0, t_end=1.0, text=""))
        s.commit()
    called: list[int] = []
    import mnema.core.diarize as dz
    monkeypatch.setattr(dz, "diarize_with_turns",
                        lambda *a, **k: called.append(1))
    tasks.run_speaker_id(jid)
    assert called == []


def test_speaker_branch_skips_write_when_cancelled_during_diarize(monkeypatch):
    """Пост-гард после диаризации: отмена, пришедшая ПОКА шла диаризация,
    не пишет метки/turns в терминальную встречу (гард на входе
    недостаточен)."""
    from mnema.core.models import Segment
    from mnema.worker import tasks
    jid = _mk_job("processing")
    with get_session() as s:
        s.add(Segment(job_id=jid, t_start=0.0, t_end=1.0, text=""))
        s.commit()
    import mnema.core.diarize as dz

    def diarize_and_cancel(*a, **k):
        # встречу отменили, пока шла диаризация
        with get_session() as s:
            s.get(Job, jid).status = "cancelled"
            s.commit()
        return ["S_1"], [], [1.0]

    monkeypatch.setattr(dz, "diarize_with_turns", diarize_and_cancel)
    tasks.run_speaker_id(jid)  # не бросает и не пишет
    with get_session() as s:
        assert s.get(Job, jid).status == "cancelled"
        seg = s.scalars(select(Segment).where(Segment.job_id == jid)).first()
        assert seg.speaker_id is None and seg.diar_label is None
        evs = [e.event for e in s.scalars(select(SessionEvent)
               .where(SessionEvent.job_id == jid)).all()]
        assert "diar_done" not in evs


def test_join_branch_skips_cancelled_job(monkeypatch):
    """Статус-гард join: steno/export для отменённой встречи не пишем
    (cancelled терминален, P2-8 — на уровне первой записи)."""
    from mnema.worker import tasks
    jid = _mk_job("cancelled")
    called: list[int] = []
    monkeypatch.setattr(tasks, "_write_steno",
                        lambda job_id, p: called.append(1))
    tasks.run_join(jid)
    assert called == []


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
