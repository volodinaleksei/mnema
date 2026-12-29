"""Качество голосового конвейера: SNR-гейт, coverage-диари, max-cosine,
отсутствие hash-мусора в живых путях (K1/K2), multi прототипы профиля.

Redis/HF недоступны: pyannote monkeypatch-ится, VAD energy, реальный ffmpeg
для синтеза и SNR-оценки.
"""
import datetime as dt
import math
import os
import struct
import wave
from pathlib import Path

import pytest
from sqlalchemy import StaticPool, create_engine, select

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-vq")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-vq")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-vq.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    return tmp_path


def _mk_wav(path: Path, seconds: float, sample_fn, sr: int = 16000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        n = int(seconds * sr)
        w.writeframes(b"".join(struct.pack("<h", int(sample_fn(i / sr)))
                               for i in range(n)))
    return path


def _loud_speech_wav(path: Path, seconds: float = 2.0) -> Path:
    """Громкий сигнал с паузами: высокая речевая энергия и высокий noise floor."""
    def f(t):
        phase = (t * 0.9) % 1.0
        if phase < 0.5:
            return 8000 * math.sin(2 * math.pi * 220 * t)
        return 0
    return _mk_wav(path, seconds, f)


def _dead_silent_wav(path: Path) -> Path:
    return _mk_wav(path, 2.0, lambda t: 0)


def _hum_flat_wav(path: Path) -> Path:
    """Шумоподобный сигнал с почти постоянной энергией: SNR ~ 0 dB."""
    return _mk_wav(path, 2.0, lambda t: 100 * math.sin(2 * math.pi * 50 * t)
                   + 50 * math.sin(2 * math.pi * 137 * t))


# ---- quality_gate (длина + SNR/уровень) --------------------------------------
def test_quality_gate_rejects_dead_mic(db):
    from mnema.core.speaker import quality_gate
    p = _dead_silent_wav(Path(os.environ["DATA_DIR"]) / "dead.wav")
    ok, reason = quality_gate(p)
    assert not ok and "тихий" in reason


def test_quality_gate_rejects_low_snr(db):
    from mnema.core.speaker import quality_gate
    p = _hum_flat_wav(Path(os.environ["DATA_DIR"]) / "hum.wav")
    ok, reason = quality_gate(p)
    assert not ok and "шум" in reason


def test_quality_gate_accepts_loud_speech(db):
    from mnema.core.speaker import quality_gate
    p = _loud_speech_wav(Path(os.environ["DATA_DIR"]) / "good.wav")
    ok, reason = quality_gate(p)
    assert ok, reason


def test_quality_gate_rejects_short(db):
    from mnema.core.speaker import quality_gate
    p = _loud_speech_wav(Path(os.environ["DATA_DIR"]) / "short.wav", 0.5)
    ok, reason = quality_gate(p)
    assert not ok and "коротко" in reason


# ---- K2: без pyannote / при отказе — None, не hash-заглушка --------------------
def test_compute_embedding_none_without_backend(db, monkeypatch):
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: None)
    from mnema.core.speaker import compute_embedding_for_file
    p = _loud_speech_wav(Path(os.environ["DATA_DIR"]) / "x.wav")
    assert compute_embedding_for_file(p) is None


def test_compute_embedding_none_when_pyannote_raises(db, monkeypatch):
    monkeypatch.setattr("mnema.core.speaker._embedding_backend",
                        lambda: "pyannote")

    def boom(path):
        raise RuntimeError("cuda oom")
    monkeypatch.setattr("mnema.core.speaker._pyannote_embedding", boom)
    from mnema.core.speaker import compute_embedding_for_file
    p = _loud_speech_wav(Path(os.environ["DATA_DIR"]) / "y.wav")
    assert compute_embedding_for_file(p) is None


# ---- V1: dominant coverage вместо середины -------------------------------------
TURNS = [[0.0, 5.0, "A"], [5.0, 10.0, "B"]]


def test_dominant_label_picks_covering_speaker():
    from mnema.core.diarize import label_at_turns
    label, cov = label_at_turns(TURNS, 4.0, 6.0)   # поровну 50/50
    assert label in ("A", "B") and cov == pytest.approx(0.5)
    label, cov = label_at_turns(TURNS, 0.2, 4.8)
    assert label == "A" and cov == pytest.approx(1.0)


def test_dominant_label_flags_overlap():
    from mnema.core.diarize import label_at_turns
    _l, cov = label_at_turns(TURNS, 2.0, 8.0)      # половина интервала в чужом turne
    assert cov < 0.7  # такой фрагмент — в embedding нельзя


def test_dominant_label_no_coverage():
    from mnema.core.diarize import label_at_turns
    assert label_at_turns([], 0.0, 1.0) == (None, 0.0)


def test_run_speaker_id_marks_overlap_multi_voice(db, tmp_path, monkeypatch):
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        s.add(m.Job(id=1, topic="T", status="processing", source="upload"))
        s.add(m.Segment(job_id=1, t_start=1.0, t_end=9.0, text="x",
                        speaker_source="unresolved"))   # стык A/B
        s.add(m.Segment(job_id=1, t_start=0.2, t_end=2.0, text="y",
                        speaker_source="unresolved"))   # чистый A
        s.commit()
    d = tmp_path / "jobs" / "1"
    d.mkdir(parents=True, exist_ok=True)
    wav = d / "meeting.wav"
    _loud_speech_wav(wav)
    monkeypatch.setattr("mnema.core.diarize.diarize_with_turns",
                        lambda wav, vad: (["A", "A"], [[0.0, 5.0, "A"],
                                                       [5.0, 10.0, "B"]],
                                          [0.5, 1.0]))
    monkeypatch.setattr("mnema.worker.tasks._run_speaker", lambda job_id: None)
    from mnema.worker.tasks import run_speaker_id
    run_speaker_id(1)
    with get_session() as s:
        segs = s.scalars(select(m.Segment).where(m.Segment.job_id == 1)
                         .order_by(m.Segment.t_start)).all()
        assert segs[0].speaker_source == "multi_voice" and segs[0].needs_review
        assert segs[1].speaker_source == "unresolved" and not segs[1].needs_review
        job = s.get(m.Job, 1)
        assert job.diar_turns == [[0.0, 5.0, "A"], [5.0, 10.0, "B"]]


def test_run_speaker_id_skips_voiceprint_when_diarization_failed(
        db, tmp_path, monkeypatch):
    """OOM/DIARIZER=off (turns=None): не даём voiceprint схлопнуть всю
    встречу в одного человека; имена очищаем, сегменты — на review (job 65).

    P1-4: без pending review-request run_join не уходит в awaiting_review и
    публикует «Голос SPEAKER_UNKNOWN», поэтому заявка для кластера обязана
    появиться. Повторный прогон не должен плодить дубли."""
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        s.add(m.Job(id=1, topic="T", status="processing", source="upload"))
        s.add(m.Segment(job_id=1, t_start=0.2, t_end=2.0, text="y",
                        speaker_name="Волков", speaker_source="voiceprint"))
        s.commit()
    d = tmp_path / "jobs" / "1"
    d.mkdir(parents=True, exist_ok=True)
    _loud_speech_wav(d / "meeting.wav")
    monkeypatch.setattr("mnema.core.diarize.diarize_with_turns",
                        lambda wav, vad: (["SPEAKER_UNKNOWN"], None, None))
    called = []
    monkeypatch.setattr("mnema.worker.tasks._run_speaker",
                        lambda job_id: called.append(job_id))
    from mnema.worker.tasks import run_speaker_id
    run_speaker_id(1)
    assert called == []
    with get_session() as s:
        seg = s.scalars(select(m.Segment).where(m.Segment.job_id == 1)).first()
        assert seg.speaker_name is None
        assert seg.needs_review is True
        ev = s.scalars(select(m.SessionEvent).where(
            m.SessionEvent.job_id == 1,
            m.SessionEvent.event == "diar_failed")).first()
        assert ev is not None
        rr = s.scalars(select(m.ReviewRequest).where(
            m.ReviewRequest.job_id == 1)).all()
        assert len(rr) == 1, "ожидалась одна review-заявка на кластер"
        assert rr[0].cluster_label == "SPEAKER_UNKNOWN"
        assert rr[0].status == "pending"
        assert rr[0].candidate_profile_id is None
        assert rr[0].answered_by is None
    # идемпотентность: повторный запуск после сбоя не создаёт дубль
    run_speaker_id(1)
    with get_session() as s:
        rr = s.scalars(select(m.ReviewRequest).where(
            m.ReviewRequest.job_id == 1)).all()
        assert len(rr) == 1, "повторный запуск создал дубль review-request"
        assert called == []


def test_merge_similar_clusters_merges_and_relabels(db):
    import mnema.core.models as m
    from mnema.core.db import get_session
    from mnema.core.speaker_match import _merge_similar_clusters
    with get_session() as s:
        s.add(m.Job(id=1, topic="T", status="processing", source="upload"))
        s.add(m.Segment(id=1, job_id=1, diar_label="A", speaker_id="A",
                        t_start=0.0, t_end=5.0, text="a"))
        s.add(m.Segment(id=2, job_id=1, diar_label="B", speaker_id="B",
                        t_start=10.0, t_end=16.0, text="b"))
        s.add(m.ReviewRequest(job_id=1, cluster_label="A", status="pending"))
        s.add(m.ReviewRequest(job_id=1, cluster_label="B", status="pending"))
        s.commit()
        segs = s.scalars(select(m.Segment).where(
            m.Segment.job_id == 1).order_by(m.Segment.t_start)).all()
        new_by, _cent, new_turns = _merge_similar_clusters(
            s, 1, segs, {"A": [segs[0]], "B": [segs[1]]},
            {"A": [1.0, 0.0], "B": [1.0, 0.0]}, set(),
            [[0.0, 5.0, "A"], [10.0, 16.0, "B"]])
        s.commit()
        assert set(new_by) == {"B"}          # B длиннее — представитель
        assert [x.diar_label for x in segs] == ["B", "B"]
        assert new_turns == [[0.0, 5.0, "B"], [10.0, 16.0, "B"]]
        rv_a = s.scalars(select(m.ReviewRequest).where(
            m.ReviewRequest.job_id == 1,
            m.ReviewRequest.cluster_label == "A")).first()
        assert rv_a.status == "superseded"


def test_merge_skips_locked_cluster(db):
    import mnema.core.models as m
    from mnema.core.db import get_session
    from mnema.core.speaker_match import _merge_similar_clusters
    with get_session() as s:
        s.add(m.Job(id=1, topic="T", status="processing", source="upload"))
        s.add(m.Segment(id=1, job_id=1, diar_label="A", speaker_id="A",
                        t_start=0.0, t_end=5.0, text="a"))
        s.add(m.Segment(id=2, job_id=1, diar_label="B", speaker_id="B",
                        t_start=10.0, t_end=16.0, text="b"))
        s.commit()
        segs = s.scalars(select(m.Segment).where(
            m.Segment.job_id == 1).order_by(m.Segment.t_start)).all()
        new_by, _cent, _turns = _merge_similar_clusters(
            s, 1, segs, {"A": [segs[0]], "B": [segs[1]]},
            {"A": [1.0, 0.0], "B": [1.0, 0.0]}, {"A"}, None)
        assert set(new_by) == {"A", "B"}


def test_run_speaker_tiny_cluster_skips_review(db, monkeypatch):
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        s.add(m.Job(id=1, topic="T", status="processing", source="upload"))
        s.add(m.VoiceProfile(id=1, employee_name="Иван", embedding=[1.0, 0.0]))
        s.add(m.Segment(id=1, job_id=1, diar_label="A", speaker_id="A",
                        t_start=0.0, t_end=1.0, text="да"))
        s.commit()
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None: [1.0, 0.0])

    class P:
        id = 1
        employee_name = "Иван"

    monkeypatch.setattr("mnema.core.speaker.match_cluster",
                        lambda emb: ("hint", P(), 0.5))
    from mnema.core.speaker_match import run_speaker
    run_speaker(1)
    with get_session() as s:
        seg = s.get(m.Segment, 1)
        # hint на коротком фрагменте не повышается до auto (обход SPEAKER_MARGIN):
        # имя не присваивается, на уточнение фрагмент не выносится
        assert seg.speaker_name is None
        assert seg.speaker_source == "unresolved"
        assert seg.needs_review is False
        pend = s.scalars(select(m.ReviewRequest).where(
            m.ReviewRequest.job_id == 1,
            m.ReviewRequest.status == "pending")).all()
        assert pend == []


def test_run_speaker_synthetic_cluster_not_tiny_skipped(db, monkeypatch):
    """Регресс P1-5: синтетический подкластер фразовой резки короче порога
    всё равно идёт на review — это отдельный голос, а не мелкий обрывок."""
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        s.add(m.Job(id=2, topic="T", status="processing", source="upload"))
        s.add(m.Segment(id=2, job_id=2, diar_label="A-p7", speaker_id="A-p7",
                        t_start=0.0, t_end=1.0, text="да"))
        s.commit()
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None: [1.0, 0.0])
    monkeypatch.setattr("mnema.core.speaker.match_cluster",
                        lambda emb: ("unresolved", None, 0.0))
    from mnema.core.speaker_match import run_speaker
    run_speaker(2)
    with get_session() as s:
        seg = s.get(m.Segment, 2)
        assert seg.needs_review is True
        pend = s.scalars(select(m.ReviewRequest).where(
            m.ReviewRequest.job_id == 2,
            m.ReviewRequest.cluster_label == "A-p7",
            m.ReviewRequest.status == "pending")).all()
        assert len(pend) == 1


def test_run_speaker_merges_same_voice_clusters(db, monkeypatch):
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        s.add(m.Job(id=1, topic="T", status="processing", source="upload",
                    diar_turns=[[0.0, 5.0, "A"], [10.0, 16.0, "B"]]))
        s.add(m.Segment(id=1, job_id=1, diar_label="A", speaker_id="A",
                        t_start=0.0, t_end=5.0, text="a"))
        s.add(m.Segment(id=2, job_id=1, diar_label="B", speaker_id="B",
                        t_start=10.0, t_end=16.0, text="b"))
        s.commit()
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None: [1.0, 0.0])
    monkeypatch.setattr("mnema.core.speaker.match_cluster",
                        lambda emb: ("unresolved", None, 0.0))
    from mnema.core.speaker_match import run_speaker
    run_speaker(1)
    with get_session() as s:
        segs = s.scalars(select(m.Segment).where(
            m.Segment.job_id == 1).order_by(m.Segment.t_start)).all()
        assert [x.diar_label for x in segs] == ["B", "B"]
        job = s.get(m.Job, 1)
        assert [t[2] for t in job.diar_turns] == ["B", "B"]
        pend = s.scalars(select(m.ReviewRequest).where(
            m.ReviewRequest.job_id == 1,
            m.ReviewRequest.status == "pending")).all()
        assert [r.cluster_label for r in pend] == ["B"]


# ---- multi_voice не получает имени при матчинге/оператором ----------------------
def _speaker_cluster_env(monkeypatch, verdict, profile_id, sim):
    import mnema.core.speaker as sp
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None: [1.0, 0.0])
    monkeypatch.setattr(sp, "match_cluster",
                        lambda emb: (verdict, _prof(profile_id), sim))


def _prof(pid):
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        return s.get(VoiceProfile, pid)


def _mkprofile(name):
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        v = VoiceProfile(employee_name=name,
                         consent_ts=dt.datetime.now(dt.timezone.utc))
        s.add(v)
        s.commit()
        s.refresh(v)
        return v.id


def test_multi_voice_segment_stays_unnamed_on_auto(db, monkeypatch):
    pid = _mkprofile("Avtomat A.A.")
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        s.add(Job(id=20, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=20, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_source="multi_voice",
                      needs_review=True))
        s.commit()
    _speaker_cluster_env(monkeypatch, "auto", pid, 0.9)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(20)
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == 20)).first()
        assert seg.speaker_source == "multi_voice"
        assert seg.speaker_name is None and seg.needs_review is True


def test_voice_mix_segment_stays_unnamed_on_auto(db, monkeypatch):
    """Операторский микс двух голосов: имя не присваивается и сегмент
    больше не ждёт уточнения."""
    pid = _mkprofile("Avtomat Mix Mix.")
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        s.add(Job(id=24, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=24, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_source="voice_mix",
                      needs_review=False))
        s.commit()
    _speaker_cluster_env(monkeypatch, "auto", pid, 0.9)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(24)
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == 24)).first()
        assert seg.speaker_source == "voice_mix"
        assert seg.speaker_name is None and seg.needs_review is False


def test_apply_review_answer_empty_name_raises_value_error(db):
    """Ядро не обходится CLI/порталом: пустое ФИО — ValueError до записи (P3-9)."""
    import pytest
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment, VoiceProfile
    from mnema.core.speaker import apply_review_answer
    with get_session() as s:
        s.add(Job(id=31, topic="t", status="awaiting_review", source="upload"))
        rv = ReviewRequest(job_id=31, cluster_label="S0", status="pending")
        s.add(rv)
        s.add(Segment(job_id=31, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_source="unresolved",
                      needs_review=True))
        s.commit()
        rid = rv.id
    with pytest.raises(ValueError):
        apply_review_answer(rid, None, "   ", True, "cli")
    with get_session() as s:
        assert s.get(ReviewRequest, rid).status == "pending"
        assert s.scalars(select(VoiceProfile)).first() is None
        assert s.scalars(select(Segment).where(Segment.job_id == 31)).first() \
            .speaker_name is None


def test_voice_mix_stays_unnamed_when_answer_is_mixed(db):
    """Ответ оператора на кластер с voice_mix: имя не присваивается миксу,
    но другие фрагменты кластера его получают."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    from mnema.core.speaker import apply_review_answer
    with get_session() as s:
        s.add(Job(id=26, topic="t", status="awaiting_review", source="upload"))
        rv = ReviewRequest(job_id=26, cluster_label="S0", status="pending")
        s.add(rv)
        s.add(Segment(job_id=26, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="miks", speaker_source="voice_mix",
                      speaker_name="Sidorov S. S.", needs_review=False))
        s.add(Segment(job_id=26, speaker_id="S0", diar_label="S0", t_start=6,
                      t_end=9, text="odin golos", speaker_source="unresolved",
                      needs_review=True))
        s.commit()
        rid = rv.id
    apply_review_answer(rid, None, "Ivanov I. I.", False, "web")
    with get_session() as s:
        mix = s.scalars(select(Segment).where(
            Segment.job_id == 26, Segment.text == "miks")).first()
        solo = s.scalars(select(Segment).where(
            Segment.job_id == 26, Segment.text == "odin golos")).first()
        assert mix.speaker_name is None and mix.speaker_source == "voice_mix"
        assert solo.speaker_name == "Ivanov I. I."


def test_run_speaker_does_not_reopen_mixed_review(db, monkeypatch):
    """Закрытый как mixed review повторный матчинг не превращает в pending."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    with get_session() as s:
        s.add(Job(id=25, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=25, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_source="voice_mix",
                      needs_review=False))
        s.add(ReviewRequest(job_id=25, cluster_label="S0", status="mixed",
                            answered_by="web"))
        s.commit()
    _speaker_cluster_env(monkeypatch, "unresolved", 0, 0.1)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(25)
    with get_session() as s:
        rrs = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 25)).all()
        assert len(rrs) == 1 and rrs[0].status == "mixed"


def test_voice_skip_segment_stays_unnamed_on_auto(db, monkeypatch):
    """Операторский пропуск говорящего: имя не присваивается даже при auto-
    вердикте, сегмент не ждёт уточнения и не участвует в embedding."""
    pid = _mkprofile("Avtomat Skip Skip.")
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        s.add(Job(id=27, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=27, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_source="voice_skip",
                      needs_review=False))
        s.commit()
    _speaker_cluster_env(monkeypatch, "auto", pid, 0.9)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(27)
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == 27)).first()
        assert seg.speaker_source == "voice_skip"
        assert seg.speaker_name is None and seg.needs_review is False


def test_run_speaker_does_not_reopen_skipped_review(db, monkeypatch):
    """Закрытый как skipped review повторный матчинг не превращает в pending."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    with get_session() as s:
        s.add(Job(id=28, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=28, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_source="voice_skip",
                      needs_review=False))
        s.add(ReviewRequest(job_id=28, cluster_label="S0", status="skipped",
                            answered_by="web"))
        s.commit()
    _speaker_cluster_env(monkeypatch, "unresolved", 0, 0.1)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(28)
    with get_session() as s:
        rrs = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 28)).all()
        assert len(rrs) == 1 and rrs[0].status == "skipped"


def test_apply_review_answer_skips_voice_skip_segment(db):
    """Ответ оператора на кластер с voice_skip: имя не присваивается
    пропущенному фрагменту, остальные фрагменты его получают."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    from mnema.core.speaker import apply_review_answer
    with get_session() as s:
        s.add(Job(id=29, topic="t", status="awaiting_review", source="upload"))
        rv = ReviewRequest(job_id=29, cluster_label="S0", status="pending")
        s.add(rv)
        s.add(Segment(job_id=29, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="propushchen", speaker_source="voice_skip",
                      needs_review=False))
        s.add(Segment(job_id=29, speaker_id="S0", diar_label="S0", t_start=6,
                      t_end=9, text="odin golos", speaker_source="unresolved",
                      needs_review=True))
        s.commit()
        rid = rv.id
    apply_review_answer(rid, None, "Ivanov I. I.", False, "web")
    with get_session() as s:
        skip = s.scalars(select(Segment).where(
            Segment.job_id == 29, Segment.text == "propushchen")).first()
        solo = s.scalars(select(Segment).where(
            Segment.job_id == 29, Segment.text == "odin golos")).first()
        assert skip.speaker_name is None and skip.speaker_source == "voice_skip"
        assert solo.speaker_name == "Ivanov I. I."


def test_operator_locked_cluster_not_renamed_by_rematch(db, monkeypatch):
    """V5: новый verdict (после backfill) не переназначает имена в кластере с
    ручным ответом оператора."""
    human = _mkprofile("Chelovek Ch.Ch.")
    wrong = _mkprofile("Nepohozhiy N.N.")
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    with get_session() as s:
        s.add(Job(id=21, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=21, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_name="Chelovek Ch.Ch.",
                      speaker_source="voiceprint"))
        s.add(ReviewRequest(job_id=21, cluster_label="S0",
                            candidate_profile_id=human, status="confirmed",
                            answered_by="web"))
        s.commit()
    _speaker_cluster_env(monkeypatch, "auto", wrong, 0.95)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(21)
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == 21)).first()
        assert seg.speaker_name == "Chelovek Ch.Ch."
        rr = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 21)).first()
        assert rr.candidate_profile_id == human


def test_reprocess_restores_locked_profile_name(db, monkeypatch):
    """Переработка (run_prep пересоздаёт сегменты) не должна терять имя,
    подтверждённое оператором: run_speaker восстанавливает его из профиля."""
    pid = _mkprofile("Operator V.V.")
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    with get_session() as s:
        s.add(Job(id=22, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=22, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_name=None,
                      speaker_source="unresolved", needs_review=False))
        s.add(ReviewRequest(job_id=22, cluster_label="S0",
                            candidate_profile_id=pid, status="confirmed",
                            answered_by="web"))
        s.commit()
    _speaker_cluster_env(monkeypatch, "auto", pid, 0.95)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(22)
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == 22)).first()
        assert seg.speaker_name == "Operator V.V."
        assert seg.speaker_source == "voiceprint"


def test_reprocess_restores_locked_guest_name(db, monkeypatch):
    """Гостевой ответ (без профиля) тоже переживает переработку: имя берётся
    из сохранённого answered_name."""
    pid = _mkprofile("Avtomat G.G.")
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    with get_session() as s:
        s.add(Job(id=23, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=23, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_name=None,
                      speaker_source="unresolved", needs_review=False))
        s.add(ReviewRequest(job_id=23, cluster_label="S0",
                            candidate_profile_id=None, similarity=None,
                            answered_name="Гость", status="confirmed",
                            answered_by="web"))
        s.commit()
    _speaker_cluster_env(monkeypatch, "auto", pid, 0.95)
    from mnema.worker.tasks import _run_speaker
    _run_speaker(23)
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == 23)).first()
        assert seg.speaker_name == "Гость"


def test_apply_review_answer_persists_answered_name(db):
    """apply_review_answer сохраняет имя ответа в review — источник для
    восстановления имени подтверждённого кластера после переработки."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    from mnema.core.speaker import apply_review_answer
    with get_session() as s:
        s.add(Job(id=32, topic="t", status="awaiting_review", source="upload"))
        rv = ReviewRequest(job_id=32, cluster_label="S0", status="pending")
        s.add(rv)
        s.add(Segment(job_id=32, speaker_id="S0", diar_label="S0", t_start=0,
                      t_end=5, text="x", speaker_source="unresolved",
                      needs_review=True))
        s.commit()
        rid = rv.id
    apply_review_answer(rid, None, "Гость", False, "web")
    with get_session() as s:
        assert s.get(ReviewRequest, rid).answered_name == "Гость"


# ---- V2: max-cosine по ref-эталонам --------------------------------------------
def test_profile_similarity_uses_max_over_refs():
    import math as _m
    from mnema.core.models import VoiceProfile
    from mnema.core.speaker import cosine, profile_similarity
    vp = VoiceProfile(employee_name="Set S.S.", embedding=[0.0, 1.0],
                      ref_embeddings=[[1.0, 0.0], [0.0, 1.0]])
    assert profile_similarity([1.0, 0.0], vp) == pytest.approx(1.0)
    assert profile_similarity([0.7, 0.7], vp) == pytest.approx(
        0.7 / _m.sqrt(0.98))
    # среднее embedding одно дало бы меньший score для второго голоса
    assert cosine([1.0, 0.0], vp.embedding) < profile_similarity([1.0, 0.0], vp)


def test_match_cluster_auto_via_ref_only_profile(db, monkeypatch):
    """Профиль без среднего embedding, но с ref узнаётся (max cosine)."""
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        s.add(VoiceProfile(employee_name="RefOnly R.R.", embedding=None,
                           ref_embeddings=[[0.0, 1.0]]))
        s.commit()
    monkeypatch.setenv("SPEAKER_T_CONFIRM", "0.65")
    monkeypatch.setenv("SPEAKER_T_HINT", "0.45")
    from mnema.core.speaker import match_cluster
    verdict, prof, sim = match_cluster([0.0, 1.0])
    assert verdict == "auto" and prof is not None and sim == pytest.approx(1.0)


# ---- S4: backfill-переборка сохраняет и записи, и кластеры ----------------------
def test_recompute_collects_samples_and_clusters(db, monkeypatch):
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: "pyannote")
    monkeypatch.setattr("mnema.core.speaker.compute_embedding_for_file",
                        lambda path: [1.0, 0.0])
    monkeypatch.setattr("mnema.core.speaker_backfill.cluster_embedding_for",
                        lambda job_id, cluster: [0.0, 1.0])
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, VoiceProfile
    with get_session() as s:
        v = VoiceProfile(employee_name="Recomp R.K.")
        s.add(v)
        s.commit()
        vid = v.id
        s.add(ReviewRequest(job_id=31, cluster_label="S0",
                            candidate_profile_id=vid, status="confirmed",
                            answered_by="web"))
        s.commit()
    d = Path(os.environ["DATA_DIR"]) / "voice_samples" / str(vid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "a.webm").write_bytes(b"x")
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        v.sample_paths = [str(d / "a.webm")]
        s.commit()
    from mnema.core.speaker_backfill import recompute_profile_embedding
    detail = recompute_profile_embedding(vid)
    assert "1 записей + 1 кластеров" in detail
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        assert len(v.ref_embeddings) == 2
        keys = v.match_stats["ref_sources"]
        assert keys[1] == "job:31:S0" and keys[0].startswith("path:")


# ---- K1: upload в api без pyannote не пишет embedding, ставит в очередь ---------
def test_upload_sample_without_backend_defers_to_worker(db, monkeypatch):
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: None)
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda name, func, *a, **kw: calls.append((name, func, a))
                        or "rqjob")
    vid = _mkprofile("K1 K.K.")
    p = _loud_speech_wav(Path(os.environ["DATA_DIR"]) / "sample.webm")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as client:
        with open(p, "rb") as fh:
            r = client.post(f"/api/voice-profiles/{vid}/sample",
                            files={"file": ("sample.webm", fh, "audio/wav")})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["pending_embedding"] is True
    assert body["worker_queued"] is True
    enr = [c for c in calls if "run_profile_sample_enroll" in str(c[1])]
    assert enr and enr[0][0] == "speaker" and enr[0][2][0] == vid
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        assert v.embedding is None  # hash-мусора больше нет
        assert len(v.sample_paths) == 1


# ---- P3-10: два эталона в одну секунду не затирают друг друга -----------------
def test_two_sample_uploads_same_second_keep_both_files(db, monkeypatch):
    """Имя эталона раньше строилось по секунде: второй upload в ту же секунду
    перезаписывал файл первого, и профиль ссылался на одну запись дважды."""
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: None)
    monkeypatch.setattr("mnema.core.speaker.quality_gate", lambda p: (True, ""))
    monkeypatch.setattr("mnema.core.queue.enqueue_job", lambda *a, **k: None)
    monkeypatch.setattr("mnema.api.voices._sample_stamp",
                        lambda: "20240101_120000")
    vid = _mkprofile("Sekunda S.S.")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as client:
        for payload in (b"first-sample", b"second-sample"):
            r = client.post(f"/api/voice-profiles/{vid}/sample",
                            files={"file": ("s.webm", payload, "audio/webm")})
            assert r.status_code == 200 and r.json()["ok"] is True
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        paths = list(s.get(VoiceProfile, vid).sample_paths)
    assert len(paths) == 2 and len(set(paths)) == 2
    assert all(Path(p).is_file() for p in paths)
    assert {Path(p).read_bytes() for p in paths} == {b"first-sample",
                                                    b"second-sample"}
    d = Path(os.environ["DATA_DIR"]) / "voice_samples" / str(vid)
    assert len(list(d.glob("sample_20240101_120000_*.webm"))) == 2


def test_unique_sample_path_retries_without_overwriting(db, monkeypatch):
    """Коллизия имени (тот же случайный суффикс) не перезаписывает эталон:
    O_EXCL-резервирование уходит на новое имя."""
    from mnema.api import voices
    d = Path(os.environ["DATA_DIR"]) / "voice_samples" / "1"
    d.mkdir(parents=True)
    monkeypatch.setattr(voices, "_sample_stamp", lambda: "20240101_120000")
    tokens = iter(["deadbeef", "deadbeef", "cafebabe"])
    monkeypatch.setattr(voices.secrets, "token_hex", lambda n: next(tokens))
    first = voices._unique_sample_path(d)
    first.write_bytes(b"keep")
    second = voices._unique_sample_path(d)
    assert first != second
    assert first.read_bytes() == b"keep"
    assert second.is_file()


def test_upload_sample_dead_mic_rejected(db, monkeypatch):
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: None)
    monkeypatch.setattr("mnema.core.queue.enqueue_job", lambda *a, **k: None)
    vid = _mkprofile("Tihiy T.T.")
    p = _dead_silent_wav(Path(os.environ["DATA_DIR"]) / "dead2.wav")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as client:
        with open(p, "rb") as fh:
            r = client.post(f"/api/voice-profiles/{vid}/sample",
                            files={"file": ("dead.webm", fh, "audio/wav")})
    assert r.status_code == 200 and r.json()["ok"] is False
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        assert not s.get(VoiceProfile, vid).sample_paths


def test_worker_sample_enroll_appends_ref_idempotent(db, monkeypatch):
    monkeypatch.setattr("mnema.core.speaker._embedding_backend", lambda: "pyannote")
    monkeypatch.setattr("mnema.core.speaker.compute_embedding_for_file",
                        lambda path: [0.0, 1.0])
    vid = _mkprofile("Sampl S.S.")
    d = Path(os.environ["DATA_DIR"]) / "voice_samples" / str(vid)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "s1.wav"
    p.write_bytes(b"x")
    from mnema.worker.tasks import run_profile_sample_enroll
    run_profile_sample_enroll(vid, str(p))
    run_profile_sample_enroll(vid, str(p))   # повтор не множит
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        assert v.ref_embeddings == [[0.0, 1.0]]
        assert v.match_stats.get("enrollments") == 1


# ---- audit фикса: legacy 32-D hash-заглушки не должны влиять на матчинг --------
def test_legacy_hash_embedding_does_not_pollute_ref_set(db):
    """Старый api писал в профиль 32-D hash. При append_ref живым 512-D legacy
    не должен попадать в ref-set (иначе перечень смешается и сечёт cosine вслепую)."""
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        v = VoiceProfile(employee_name="Legasy L.L.", embedding=[0.11] * 32)
        s.add(v)
        s.commit()
        vid = v.id
    from mnema.core.speaker_backfill import append_ref
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        assert append_ref(v, [0.0] + [1.0] * 511, "job:1:S0") is True
        s.commit()
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        assert [len(r) for r in v.ref_embeddings] == [512]  # 32-D hash отсекается
        assert len(v.embedding) == 512


def test_profile_similarity_skips_dim_mismatch():
    from mnema.core.models import VoiceProfile
    from mnema.core.speaker import profile_similarity
    vp = VoiceProfile(employee_name="Mix M.M.", embedding=[0.1] * 32,
                      ref_embeddings=[[0.1] * 32, [0.0, 1.0]])
    assert profile_similarity([0.0, 1.0], vp) == pytest.approx(1.0)   # по 2-D ref
    assert profile_similarity([1.0, 0.0], vp) == pytest.approx(0.0)   # 32-D игнор


def test_mean_embedding_ignores_foreign_dims():
    import math
    from mnema.core.speaker_backfill import mean_embedding
    m = mean_embedding([[1.0, 0.0], [0.5, 0.5], [9.0] * 32])
    assert len(m) == 2 and math.isclose(math.hypot(*m), 1.0)
    assert m[0] == pytest.approx(0.75 / math.hypot(0.75, 0.25))  # 32-D не вплетается
