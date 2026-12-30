"""Улучшения распознавания голосов (аудит 12.2026, приоритеты 0-2):
модель WeSpeaker + совместимость профилей, margin, калибровка, диагностика,
авто-rematch, взвешенный центроид, pyannote 4 API и анти-шум phrase_resort.
"""
import datetime as dt
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import StaticPool, create_engine, select

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-vi")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-vi")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-vi.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def db(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    for key in ("SPEAKER_T_CONFIRM", "SPEAKER_T_HINT", "SPEAKER_MARGIN",
                "EMBEDDING_MODEL", "PHRASE_NEW_COS"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def _profile(name, **kw):
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        v = VoiceProfile(employee_name=name,
                         consent_ts=dt.datetime.now(dt.timezone.utc), **kw)
        s.add(v)
        s.commit()
        s.refresh(v)
        return v.id


# ---- P1.6: модель/совместимость ------------------------------------------------
def test_embedding_model_default_is_wespeaker(db, monkeypatch):
    from mnema.core.speaker import embedding_dim, embedding_model
    assert embedding_model() == "pyannote/wespeaker-voxceleb-resnet34-LM"
    assert embedding_dim() == 256
    monkeypatch.setenv("EMBEDDING_MODEL", "pyannote/embedding")
    assert embedding_dim() == 512


def test_profile_similarity_skips_other_model(db):
    from mnema.core.models import VoiceProfile
    from mnema.core.speaker import profile_similarity
    vp = VoiceProfile(employee_name="Old", embedding=[1.0, 0.0],
                      ref_embeddings=[[1.0, 0.0]],
                      match_stats={"embedding_model": "pyannote/embedding"})
    assert profile_similarity([1.0, 0.0], vp) == 0.0


def test_profile_needs_reembed_legacy_32d(db):
    from mnema.core.models import VoiceProfile
    from mnema.core.speaker import (profile_has_compatible_embedding,
                                    profile_needs_reembed)
    legacy = VoiceProfile(employee_name="Legacy", embedding=[0.1] * 32)
    assert profile_needs_reembed(legacy) is True
    assert profile_has_compatible_embedding(legacy) is False
    good = VoiceProfile(employee_name="Good", embedding=[0.1] * 256,
                        match_stats={"embedding_model":
                                     "pyannote/wespeaker-voxceleb-resnet34-LM"})
    assert profile_needs_reembed(good) is False


def test_match_cluster_margin_downgrades_to_hint(db, monkeypatch):
    _profile("A", embedding=[1.0, 0.0])
    import math
    _profile("B", embedding=[0.99, math.sqrt(1 - 0.99 ** 2)])
    monkeypatch.setenv("SPEAKER_T_CONFIRM", "0.60")
    monkeypatch.setenv("SPEAKER_T_HINT", "0.30")
    monkeypatch.setenv("SPEAKER_MARGIN", "0.05")
    from mnema.core.speaker import match_cluster
    verdict, prof, sim = match_cluster([1.0, 0.0])
    assert verdict == "hint" and prof is not None and sim == pytest.approx(1.0)


def test_match_cluster_margin_zero_auto(db, monkeypatch):
    _profile("A", embedding=[1.0, 0.0])
    _profile("B", embedding=[1.0, 0.0])
    monkeypatch.setenv("SPEAKER_T_CONFIRM", "0.60")
    monkeypatch.setenv("SPEAKER_T_HINT", "0.30")
    monkeypatch.setenv("SPEAKER_MARGIN", "0")
    from mnema.core.speaker import match_cluster
    verdict, prof, _sim = match_cluster([1.0, 0.0])
    assert verdict == "auto" and prof is not None


def test_append_ref_resets_refs_on_model_switch(db):
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    from mnema.core.speaker_backfill import append_ref
    with get_session() as s:
        v = VoiceProfile(employee_name="Switch",
                         embedding=[1.0, 0.0],
                         ref_embeddings=[[1.0, 0.0]],
                         match_stats={"embedding_model": "old/model",
                                      "ref_sources": ["job:1:S0"]})
        s.add(v)
        s.commit()
        assert append_ref(v, [0.0, 1.0], "job:2:S0") is True
        s.commit()
        assert v.ref_embeddings == [[0.0, 1.0]]
        assert v.match_stats["embedding_model"] != "old/model"
        assert v.match_stats["ref_sources"] == ["job:2:S0"]


# ---- P0.2: калибровка ----------------------------------------------------------
def test_calibration_suggest_thresholds_separates_speakers():
    from mnema.core.voice_calibration import suggest_thresholds
    res = suggest_thresholds([0.80, 0.85, 0.90], [0.10, 0.15, 0.20])
    assert res["same_pairs"] == 3 and res["diff_pairs"] == 3
    assert res["t_confirm"] >= 0.20
    assert res["t_hint"] is not None and res["t_hint"] <= res["t_confirm"]
    assert res["eer"] is not None


def test_calibration_empty_returns_none_thresholds():
    from mnema.core.voice_calibration import suggest_thresholds
    res = suggest_thresholds([], [])
    assert res["t_confirm"] is None and res["t_hint"] is None
    assert res["eer"] is None


def test_collect_pair_scores_same_and_diff():
    from mnema.core.voice_calibration import collect_pair_scores
    same, diff = collect_pair_scores({
        1: [[1.0, 0.0], [0.9, 0.1]],
        2: [[0.0, 1.0]],
    })
    assert len(same) == 1 and same[0] > 0.9
    assert len(diff) == 2 and max(diff) < 0.2


# ---- P0.3: диагностика ---------------------------------------------------------
def test_collect_diagnostics_counts(db):
    from mnema.core.db import get_session
    from mnema.core.models import (Job, ReviewRequest, Segment, SessionEvent,
                                   VoiceProfile)
    from mnema.core.voice_diagnostics import collect_diagnostics
    _profile("Legacy", embedding=[0.1] * 32)
    _profile("Good", embedding=[0.1] * 256,
             match_stats={"embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM"})
    with get_session() as s:
        s.add(Job(id=1, topic="t", status="done", source="upload"))
        s.add(Segment(job_id=1, t_start=0, t_end=5, text="a",
                      speaker_source="unresolved"))
        s.add(Segment(job_id=1, t_start=5, t_end=8, text="b",
                      speaker_source="voiceprint"))
        s.add(ReviewRequest(job_id=1, cluster_label="A", status="pending"))
        s.add(ReviewRequest(job_id=1, cluster_label="B", status="timeout"))
        s.add(SessionEvent(job_id=1, event="diar_failed"))
        s.commit()
    d = collect_diagnostics(include_calibration=False)
    assert d["profiles"]["total"] == 2
    assert d["profiles"]["needs_reembed"] == 1
    assert d["segments"]["total"] == 2
    assert d["segments"]["by_source"]["unresolved"]["segments"] == 1
    assert d["reviews"]["pending"] == 1 and d["reviews"]["timeout"] == 1
    assert d["diarization"]["diar_failed_jobs"] == 1


# ---- P0.4: авто-rematch --------------------------------------------------------
def test_pending_review_job_ids_and_rematch(db, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest
    import mnema.core.speaker_backfill as sb
    with get_session() as s:
        s.add(Job(id=5, topic="a", status="awaiting_review", source="upload"))
        s.add(Job(id=7, topic="b", status="awaiting_review", source="upload"))
        s.add(ReviewRequest(job_id=5, cluster_label="A", status="pending"))
        s.add(ReviewRequest(job_id=7, cluster_label="B", status="pending"))
        s.add(ReviewRequest(job_id=7, cluster_label="C", status="pending"))
        s.commit()
    assert sb.pending_review_job_ids(limit=10) == [7, 5]
    calls = []
    monkeypatch.setattr(sb, "rematch_job", lambda jid: calls.append(jid))
    assert sb.rematch_pending_jobs(limit=1) == [7]
    assert calls == [7]


def test_enroll_enqueues_pending_rematch(db, monkeypatch):
    calls = []
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: "pyannote")
    monkeypatch.setattr("mnema.core.speaker_backfill.cluster_embedding_for",
                        lambda jid, cl: [1.0, 0.0])
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda name, func, *a, **kw: calls.append((name, func, kw)) or "rq")
    monkeypatch.setattr("mnema.worker.tasks._enqueue_rematch_pending",
                        lambda: calls.append(("speaker", "rematch", {})))
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    with get_session() as s:
        s.add(Job(id=42, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=42, t_start=0, t_end=5, text="x",
                      speaker_source="voiceprint", speaker_id="S0",
                      diar_label="S0"))
        s.add(ReviewRequest(job_id=42, cluster_label="S0",
                            status="confirmed", answered_by="web"))
        s.commit()
    pid = _profile("Enr", embedding=None)
    with get_session() as s:
        r = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 42)).first()
        r.candidate_profile_id = pid
        s.commit()
    from mnema.worker.tasks import run_voice_enroll
    run_voice_enroll(42, "S0")
    assert any(c[1] == "rematch" for c in calls)


def test_run_repair_profiles_only_bad(db, monkeypatch):
    sp = db / "sample_bad.wav"
    sp.write_bytes(b"x")
    _profile("Bad", embedding=[0.1] * 32, sample_paths=[str(sp)])
    _profile("Good", embedding=[0.1] * 256,
             match_stats={"embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM"})
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: "pyannote")
    done = []
    monkeypatch.setattr("mnema.worker.tasks.run_reverify_profile",
                        lambda pid: done.append(pid))
    monkeypatch.setattr("mnema.worker.tasks._enqueue_rematch_pending", lambda: None)
    from mnema.worker.tasks import run_repair_profiles
    run_repair_profiles()
    assert len(done) == 1
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        rows = {v.employee_name: v for v in
                s.scalars(select(VoiceProfile)).all()}
        # Bad: попытка не дала совместимого эталона — снимок источников зафиксирован
        assert rows["Bad"].match_stats["repair_failed_keys"] == [f"path:{sp}"]
        assert rows["Bad"].match_stats["repair_attempt_ts"]
        # Good не тронут
        assert "repair_failed_keys" not in (rows["Good"].match_stats or {})


def test_run_repair_profiles_skips_profiles_without_live_sources(db, monkeypatch):
    # легаси-вектор есть, но ни живых записей, ни подтверждённых кластеров —
    # пересобирать не из чего: не трогаем (иначе repair зацикливается)
    _profile("Gone", embedding=[0.1] * 32, sample_paths=["/nonexistent/x.wav"])
    _profile("Fresh", embedding=[0.1] * 32)
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: "pyannote")
    done = []
    monkeypatch.setattr("mnema.worker.tasks.run_reverify_profile",
                        lambda pid: done.append(pid))
    monkeypatch.setattr("mnema.worker.tasks._enqueue_rematch_pending", lambda: None)
    from mnema.worker.tasks import run_repair_profiles
    run_repair_profiles()
    assert done == []


# ---- P1.8: взвешенный центроид -------------------------------------------------
def test_cluster_embedding_weights_by_duration(db, monkeypatch):
    from mnema.core import embedding
    from mnema.core.models import Segment

    def fake_extract(src, t0, t1, dst):
        Path(dst).write_text(f"{t0:.3f};{t1:.3f}", encoding="utf-8")

    def fake_compute(path):
        t0s, t1s = Path(path).read_text(encoding="utf-8").split(";")
        t0, t1 = float(t0s), float(t1s)
        return [1.0, 0.0] if t0 < 5 else [0.0, 1.0]

    monkeypatch.setattr("mnema.core.embedding.extract_wav_slice", fake_extract)
    monkeypatch.setattr("mnema.core.embedding.compute_embedding_for_file", fake_compute)
    segs = [Segment(job_id=1, t_start=0.0, t_end=2.0, text="a"),
            Segment(job_id=1, t_start=10.0, t_end=20.0, text="b")]
    vec = embedding.cluster_embedding(Path("/unused.wav"), segs, turns=None)
    assert vec is not None and vec[1] > 0.9   # длинный фрагмент доминирует


# ---- P2.10: уведомления/напоминания по уточнениям -----------------------------
def test_notify_review_pending_dedups(db):
    from mnema.core.db import get_session
    from mnema.core.models import Job, Notification, ReviewRequest, SessionEvent
    from mnema.core.pipeline import notify_review_pending
    with get_session() as s:
        s.add(Job(id=81, topic="Встреча", status="awaiting_review",
                  source="upload",
                  review_deadline=dt.datetime.now(dt.timezone.utc)
                  + dt.timedelta(hours=12)))
        s.add(ReviewRequest(job_id=81, cluster_label="S0", status="pending"))
        s.commit()
    assert notify_review_pending(81, reminder=False) is True
    assert notify_review_pending(81, reminder=False) is False
    with get_session() as s:
        assert s.scalars(select(Notification).where(
            Notification.dedup_key == "review:81:review_pending")).first() is not None
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 81,
            SessionEvent.event == "review_pending")).first() is not None


def test_review_timeout_check_sends_reminder_before_deadline(db, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, SessionEvent
    from mnema.core.pipeline import review_timeout_check
    monkeypatch.setenv("REVIEW_TIMEOUT_HOURS", "48")
    monkeypatch.setenv("REVIEW_REMINDER_HOURS", "6")
    with get_session() as s:
        s.add(Job(id=82, topic="Скоро", status="awaiting_review",
                  source="upload",
                  review_deadline=dt.datetime.now(dt.timezone.utc)
                  + dt.timedelta(hours=1)))
        s.add(ReviewRequest(job_id=82, cluster_label="S0", status="pending"))
        s.commit()
    assert review_timeout_check() == 0
    with get_session() as s:
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 82,
            SessionEvent.event == "review_reminder")).first() is not None
        assert s.get(Job, 82).status == "awaiting_review"


def test_enqueue_rematch_pending_respects_kill_switch(db, monkeypatch):
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda name, func, *a, **kw: calls.append((name, func, kw)))
    monkeypatch.setenv("SPEAKER_REMATCH_PENDING", "1")
    from mnema.worker.tasks import _enqueue_rematch_pending
    _enqueue_rematch_pending()
    assert calls and calls[0][1] == "mnema.worker.tasks.run_rematch_pending"
    calls.clear()
    monkeypatch.setenv("SPEAKER_REMATCH_PENDING", "0")
    _enqueue_rematch_pending()
    assert calls == []


def test_request_profile_repair_marks_and_debounces(db, monkeypatch):
    sp = db / "s.wav"
    sp.write_bytes(b"x")
    pid = _profile("Legacy", embedding=[0.1] * 32, sample_paths=[str(sp)])
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda name, func, *a, **kw: (calls.append((name, func, kw)) or "rq"))
    monkeypatch.delenv("VOICE_AUTO_REPAIR", raising=False)
    from mnema.core.speaker_backfill import request_profile_repair
    assert request_profile_repair() is True
    assert calls and calls[0][1] == "mnema.worker.tasks.run_repair_profiles"
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        assert s.get(VoiceProfile, pid).match_stats["repair_requested_ts"]
    assert request_profile_repair() is False
    assert len(calls) == 1


def test_request_profile_repair_no_mark_when_queue_unavailable(db, monkeypatch):
    """При недоступной очереди метка не ставится и следующий тик повторит."""
    sp = db / "s.wav"
    sp.write_bytes(b"x")
    pid = _profile("Legacy", embedding=[0.1] * 32, sample_paths=[str(sp)])
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **kw: None)
    monkeypatch.delenv("VOICE_AUTO_REPAIR", raising=False)
    from mnema.core.speaker_backfill import request_profile_repair
    assert request_profile_repair() is False
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        assert "repair_requested_ts" not in (s.get(VoiceProfile, pid).match_stats or {})
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **kw: "rq")
    assert request_profile_repair() is True


def test_request_profile_repair_stops_without_new_sources(db, monkeypatch):
    """repair_failed_keys гасит авто-repair, пока живые источники не выросли."""
    sp = db / "s.wav"
    sp.write_bytes(b"x")
    pid = _profile("Legacy", embedding=[0.1] * 32, sample_paths=[str(sp)],
                   match_stats={"repair_failed_keys": [f"path:{sp}"]})
    monkeypatch.delenv("VOICE_AUTO_REPAIR", raising=False)
    monkeypatch.setattr("mnema.core.queue.enqueue_job", lambda *a, **kw: "rq")
    from mnema.core.speaker_backfill import request_profile_repair
    assert request_profile_repair() is False
    sp2 = db / "s2.wav"
    sp2.write_bytes(b"y")
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        v = s.get(VoiceProfile, pid)
        v.sample_paths = [str(sp), str(sp2)]
        s.commit()
    assert request_profile_repair() is True


def test_request_profile_repair_kill_switch(db, monkeypatch):
    sp = db / "s.wav"
    sp.write_bytes(b"x")
    _profile("Legacy", embedding=[0.1] * 32, sample_paths=[str(sp)])
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **kw: calls.append(a))
    monkeypatch.setenv("VOICE_AUTO_REPAIR", "0")
    from mnema.core.speaker_backfill import request_profile_repair
    assert request_profile_repair() is False
    assert calls == []


# ---- ревью-раунд 2: общие хелперы, батчинг repair, гость ----------------------
def test_pyannote_policy_is_single_source():
    """Политика версии/токена pyannote должна жить в одном месте: две копии
    разъехались бы молча (одна загрузка уехала бы на новый API, другая нет)."""
    from mnema.core import diarize, pyannote_compat, speaker
    assert diarize._pyannote_major is speaker._pyannote_major
    assert diarize._pyannote_major is pyannote_compat.pyannote_major
    assert diarize._auth_kwargs is speaker._auth_kwargs
    assert diarize._auth_kwargs is pyannote_compat.auth_kwargs


def test_run_repair_profiles_batches_and_continues(db, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: "pyannote")
    for i in range(6):
        sp = db / f"s{i}.wav"
        sp.write_bytes(b"x")
        _profile(f"P{i}", embedding=[0.1] * 32, sample_paths=[str(sp)])

    def fake_repair(pid):
        # как настоящий reverify: профиль становится совместимым
        with get_session() as s:
            v = s.get(VoiceProfile, pid)
            v.embedding = [0.1] * 256
            stats = dict(v.match_stats or {})
            stats["embedding_model"] = "pyannote/wespeaker-voxceleb-resnet34-LM"
            v.match_stats = stats
            s.commit()
    done = []

    def rec(pid):
        done.append(pid)
        fake_repair(pid)
    monkeypatch.setattr("mnema.worker.tasks.run_reverify_profile", rec)
    monkeypatch.setattr("mnema.worker.tasks._enqueue_rematch_pending", lambda: None)
    enq = []
    enq_kw: list[dict] = []

    def fake_enqueue(name, func, *a, **kw):
        enq.append(func)
        enq_kw.append(kw)
        return "rq"

    monkeypatch.setattr("mnema.core.queue.enqueue_job", fake_enqueue)
    from mnema.worker.tasks import _REPAIR_BATCH, run_repair_profiles
    run_repair_profiles()
    assert len(done) == _REPAIR_BATCH == 5
    assert enq == ["mnema.worker.tasks.run_repair_profiles"]
    # continuation не должен сам себя подавлять: выполняющаяся копия лежит
    # в StartedJobRegistry, и dedupe_started нашёл бы её вместо постановки
    assert enq_kw[0].get("dedupe") is True
    assert not enq_kw[0].get("dedupe_started"), \
        "continuation с dedupe_started подавляет сам себя"
    enq.clear()
    enq_kw.clear()
    run_repair_profiles()
    assert len(done) == 6
    assert enq == []  # кандидаты кончились — продолжение не нужно


def test_run_repair_profiles_attempt_ts_before_repair(db, monkeypatch):
    """Штамп попытки ставится ДО пересборки: kill по timeout не должен
    стирать учёт уже обработанного профиля."""
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    seen = {}

    def fake_repair(pid):
        with get_session() as s:
            v = s.get(VoiceProfile, pid)
            seen["had_attempt"] = "repair_attempt_ts" in (v.match_stats or {})
    sp = db / "s.wav"
    sp.write_bytes(b"x")
    _profile("P", embedding=[0.1] * 32, sample_paths=[str(sp)])
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: "pyannote")
    monkeypatch.setattr("mnema.worker.tasks.run_reverify_profile", fake_repair)
    monkeypatch.setattr("mnema.worker.tasks._enqueue_rematch_pending", lambda: None)
    from mnema.worker.tasks import run_repair_profiles
    run_repair_profiles()
    assert seen["had_attempt"] is True


def test_request_profile_repair_debounce_before_heavy_check(db, monkeypatch):
    """Свежий штамп пропускает профиль ДО тяжёлого расчёта источников."""
    calls = []
    import mnema.core.speaker_backfill as sb
    real = sb.profile_repair_source_keys
    monkeypatch.setattr(sb, "profile_repair_source_keys",
                        lambda s, v: calls.append(1) or real(s, v))
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    _profile("Fresh", embedding=[0.1] * 32,
             match_stats={"repair_attempt_ts": now_iso})
    monkeypatch.delenv("VOICE_AUTO_REPAIR", raising=False)
    assert sb.request_profile_repair() is False
    assert calls == []


# ---- гость не должен обучать подсказанный профиль -----------------------------
def test_guest_answer_clears_hinted_candidate(db):
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment, VoiceProfile
    pid = _profile("Employee", embedding=[0.1] * 256,
                   match_stats={"embedding_model":
                                "pyannote/wespeaker-voxceleb-resnet34-LM"})
    with get_session() as s:
        s.add(Job(id=90, topic="t", status="awaiting_review", source="upload"))
        s.add(Segment(job_id=90, t_start=0, t_end=5, text="x",
                      speaker_id="S0", diar_label="S0",
                      speaker_source="unresolved"))
        r = ReviewRequest(job_id=90, cluster_label="S0", status="pending",
                          candidate_profile_id=pid, similarity=0.5)
        s.add(r)
        s.commit()
        rid = r.id
    from mnema.core.speaker import apply_review_answer
    name = apply_review_answer(rid, None, "Гость", False, "ops")
    assert name == "Гость"
    with get_session() as s:
        r = s.get(ReviewRequest, rid)
        assert r.candidate_profile_id is None
        assert r.similarity is None
        assert (s.get(VoiceProfile, pid).match_stats or {}).get("confirmed") is None


def test_request_profile_repair_skips_empty_new_profile(db, monkeypatch):
    _profile("Empty")
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **kw: calls.append(a))
    from mnema.core.speaker_backfill import request_profile_repair
    assert request_profile_repair() is False
    assert calls == []
