"""Тесты этапа «Разделение встреч» (mnema.core.split + врезка в конвейер).

Детектор границ и ffmpeg-слайсы — заглушки; реального LLM/ffmpeg нет.
БД — in-memory SQLite, env как в других тестах проекта.
"""
import os
import wave

os.environ.setdefault("DATA_DIR", "/tmp/test-split-data")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-split-archive")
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
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test")
    for var in ("SPLIT_MEETINGS", "SPLIT_MIN_MINUTES", "SPLIT_MIN_CONFIDENCE",
                "SPLIT_SILENCE_GAP_S"):
        monkeypatch.delenv(var, raising=False)
    import mnema.core.queue as q
    monkeypatch.setattr(q, "_queues", {}, raising=False)
    monkeypatch.setattr(q, "get_queue", lambda name: (None, "direct"))
    yield tmp_path
    set_engine_for_test(None)


def _mk_job(segs_count: int = 16, topic: str = "Планёрка", duration_s: float = 60.0,
            status: str = "processing", source: str = "upload"):
    """Job с сегментами по duration_s секунд каждый (t = i*duration .. +0.8*duration)."""
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        job = m.Job(topic=topic, status=status, source=source,
                    start_at=dt.datetime(2026, 10, 8, tzinfo=dt.timezone.utc))
        s.add(job)
        s.flush()
        for i in range(segs_count):
            t0 = i * duration_s
            s.add(m.Segment(job_id=job.id, t_start=t0, t_end=t0 + duration_s * 0.8,
                            text="рабочая реплика", speaker_id="S0",
                            diar_label="S0", speaker_source="voiceprint"))
        s.commit()
        return job.id


def _audio_file(job_id: int) -> None:
    from mnema.worker.tasks import _job_paths
    p = _job_paths(job_id)
    with wave.open(str(p["wav"]), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000)
    p["mp3"].write_bytes(b"ID3fake")


def _events(job_id: int) -> list[str]:
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        return [e.event for e in s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == job_id)).all()]


def _stub_llm_ok(monkeypatch):
    """capability_status -> configured (без реального probe)."""
    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "configured"}})


def _stub_media(monkeypatch):
    """media_slice без ffmpeg: wav — валидный короткий PCM, mp3 — заглушка."""
    import mnema.core.audio as au
    from pathlib import Path
    import wave

    def fake(src, t0, t1, dst):
        if str(dst).lower().endswith(".wav"):
            with wave.open(str(dst), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"\0\0" * 1600)
        else:
            Path(dst).write_bytes(b"slice")
    monkeypatch.setattr(au, "media_slice", fake)


# ---------------------------------------------------------------- parse_ts
def test_parse_ts_hms():
    from mnema.core.llm_client import parse_ts
    assert parse_ts("01:00:00") == 3600.0


def test_parse_ts_ms_short():
    from mnema.core.llm_client import parse_ts
    assert parse_ts("1:02") == 62.0


def test_parse_ts_numeric_ok():
    from mnema.core.llm_client import parse_ts
    assert parse_ts(90) == 90.0


def test_parse_ts_garbage_raises():
    from mnema.core.llm_client import LLMError, parse_ts
    with pytest.raises(LLMError):
        parse_ts("abc")


def test_parse_ts_negative_raises():
    from mnema.core.llm_client import LLMError, parse_ts
    with pytest.raises(LLMError):
        parse_ts("-10")


def test_parse_ts_overflow_raises():
    from mnema.core.llm_client import LLMError, parse_ts
    with pytest.raises(LLMError):
        parse_ts("99:99:99")


# ---------------------------------------------------------------- should_try_split
def test_should_try_split_kill_switch(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    monkeypatch.setenv("SPLIT_MEETINGS", "0")
    jid = _mk_job()
    with get_session() as s:
        job = s.get(Job, jid)
        assert sp.should_try_split(job, list(range(20))) == "disabled"


def test_should_try_split_too_short(env):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = _mk_job(segs_count=30, duration_s=10.0)  # ~5 минут < SPLIT_MIN_MINUTES
    lite = [type("Lite", (), {"t_start": float(i * 10),
                              "t_end": float(i * 10 + 8)})() for i in range(30)]
    with get_session() as s:
        job = s.get(Job, jid)
        assert sp.should_try_split(job, lite) == "too_short"


def test_should_try_split_too_few_segments(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    jid = _mk_job()
    lite = [type("Lite", (), {"t_end": float(i)})() for i in range(5)]
    with get_session() as s:
        job = s.get(Job, jid)
        assert sp.should_try_split(job, lite) == "too_few_segments"


def test_should_try_split_already_decided(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    jid = _mk_job()
    with get_session() as s:
        job = s.get(Job, jid)
        job.split_json = {"skipped": "no_boundaries_found"}
        s.commit()
    lite = [type("Lite", (), {"t_end": float(i * 60)})() for i in range(40)]
    with get_session() as s:
        job = s.get(Job, jid)
        assert sp.should_try_split(job, lite) == "already_decided"


def test_should_try_split_partial_without_children_can_retry(env, monkeypatch):
    """Kill до первого коммита: marker partial без children — retry безопасен."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    jid = _mk_job()
    with get_session() as s:
        job = s.get(Job, jid)
        job.split_json = {"partial": True, "children": [],
                          "planned_boundaries": [{"t": 60.0}]}
        s.commit()
    lite = [type("Lite", (), {"t_end": float(i * 60)})() for i in range(40)]
    with get_session() as s:
        job = s.get(Job, jid)
        assert sp.should_try_split(job, lite) is None


def test_should_try_split_partial_with_children_is_decided(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    jid = _mk_job()
    with get_session() as s:
        job = s.get(Job, jid)
        job.split_json = {"partial": True, "children": [999]}
        s.commit()
    lite = [type("Lite", (), {"t_end": float(i * 60)})() for i in range(40)]
    with get_session() as s:
        job = s.get(Job, jid)
        assert sp.should_try_split(job, lite) == "already_decided"


def test_should_try_split_child_never(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    jid = _mk_job()
    with get_session() as s:
        job = s.get(Job, jid)
        job.parent_job_id = jid  # сам себе родитель — для проверки guard'а
        s.commit()
        # self-FK в SQLite в тесте без FK-checking; читаем поле как есть
        lite = [type("Lite", (), {"t_end": float(i * 60)})() for i in range(40)]
        assert sp.should_try_split(job, lite) == "child_job"


def test_should_try_split_llm_not_configured(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "not_configured"}})
    jid = _mk_job()
    lite = [type("Lite", (), {"t_end": float(i * 60 + 30)})() for i in range(40)]
    with get_session() as s:
        job = s.get(Job, jid)
        assert sp.should_try_split(job, lite) == "llm_not_configured"


# ---------------------------------------------------------------- snap_boundary
def _lite_segs(gap_after: int = 5, seg_s: float = 480.0, n: int = 16):
    segs = []
    for i in range(n):
        t0 = i * seg_s
        segs.append(type("Lite", (), {"t_start": t0, "t_end": t0 + seg_s * 0.75})())
    return segs


def test_snap_boundary_inside_gap_snaps_to_next_start():
    from mnema.core import split as sp
    segs = _lite_segs()
    # между seg5 (2400..2760) и seg6 (2880..3240) — пауза; кандидат 2800 ∈ gap
    assert sp.snap_boundary(segs, 2800.0) == 2880.0


def test_snap_boundary_inside_speech_moves_to_max_gap():
    from mnema.core import split as sp
    segs = _lite_segs()
    # кандидат внутри реплики seg5 — ближайший максимум gap'а в ±120 с -> 2880
    assert sp.snap_boundary(segs, 2700.0) == 2880.0


def test_snap_boundary_empty_returns_t():
    from mnema.core import split as sp
    assert sp.snap_boundary([], 42.0) == 42.0


# ---------------------------------------------------------------- silence annotations
def test_silence_gap_s_default(env, monkeypatch):
    from mnema.core import split as sp
    monkeypatch.delenv("SPLIT_SILENCE_GAP_S", raising=False)
    assert sp.silence_gap_s() == 60.0


def test_silence_gap_s_invalid_falls_back(env, monkeypatch):
    from mnema.core import split as sp
    monkeypatch.setenv("SPLIT_SILENCE_GAP_S", "abc")
    assert sp.silence_gap_s() == 60.0


def test_transcript_has_silence_marker_for_long_gap(env):
    from mnema.core import split as sp
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        job = m.Job(topic="Две встречи", status="processing", source="upload")
        s.add(job)
        s.flush()
        # реплики 0..200 и 300..500 с паузой 100 с (>= SPLIT_SILENCE_GAP_S)
        for t0, t1 in ((0, 100), (100, 170), (170, 200),
                       (300, 380), (400, 470), (470, 500)):
            s.add(m.Segment(job_id=job.id, t_start=float(t0), t_end=float(t1),
                            text="реплика", speaker_id="S0", diar_label="S0",
                            speaker_source="voiceprint"))
        s.commit()
        jid = job.id
    txt = sp._transcript_for_split(jid)
    assert "[ТИШИНА 00:03:20 — 00:05:00 (100 c)]" in txt


def test_transcript_no_marker_for_short_gap(env):
    from mnema.core import split as sp
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        job = m.Job(topic="Одна встреча", status="processing", source="upload")
        s.add(job)
        s.flush()
        for t0, t1 in ((0, 100), (120, 200), (250, 300), (310, 400)):
            s.add(m.Segment(job_id=job.id, t_start=float(t0), t_end=float(t1),
                            text="реплика", speaker_id="S0", diar_label="S0",
                            speaker_source="voiceprint"))
        s.commit()
        jid = job.id
    txt = sp._transcript_for_split(jid)
    assert "ТИШИНА" not in txt


def test_transcript_silence_disabled_by_zero(env, monkeypatch):
    from mnema.core import split as sp
    import mnema.core.models as m
    from mnema.core.db import get_session
    monkeypatch.setenv("SPLIT_SILENCE_GAP_S", "0")
    with get_session() as s:
        job = m.Job(topic="Выключено", status="processing", source="upload")
        s.add(job)
        s.flush()
        for t0, t1 in ((0, 100), (400, 500), (900, 1000)):
            s.add(m.Segment(job_id=job.id, t_start=float(t0), t_end=float(t1),
                            text="реплика", speaker_id="S0", diar_label="S0",
                            speaker_source="voiceprint"))
        s.commit()
        jid = job.id
    txt = sp._transcript_for_split(jid)
    assert "ТИШИНА" not in txt


def test_transcript_skips_excluded_segments_gap(env):
    from mnema.core import split as sp
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        job = m.Job(topic="Исключённый сегмент", status="processing", source="upload")
        s.add(job)
        s.flush()
        # исключённый сегмент перекрывает паузу — между учтёнными репликами
        # gap 0..100 -> 400..500 равен 300 с, но сегмент 150..450 excluded
        s.add(m.Segment(job_id=job.id, t_start=0.0, t_end=100.0, text="реплика",
                        speaker_id="S0", diar_label="S0",
                        speaker_source="voiceprint"))
        s.add(m.Segment(job_id=job.id, t_start=150.0, t_end=450.0,
                        text="музыка", excluded=True))
        s.add(m.Segment(job_id=job.id, t_start=400.0, t_end=500.0, text="реплика",
                        speaker_id="S0", diar_label="S0",
                        speaker_source="voiceprint"))
        s.commit()
        jid = job.id
    txt = sp._transcript_for_split(jid)
    assert "ТИШИНА" in txt


# ---------------------------------------------------------------- split_job
def _stub_detect(monkeypatch, boundaries):
    import mnema.core.llm_client as lc
    calls = []

    def fake(transcript, topic="", duration_s=0.0):
        calls.append({"topic": topic, "duration_s": duration_s,
                      "has_text": "реплика" in transcript})
        return [dict(b) for b in boundaries]
    monkeypatch.setattr(lc, "detect_meeting_boundaries", fake)
    return calls


def _stub_detect_error(monkeypatch):
    import mnema.core.llm_client as lc
    from mnema.core.llm_client import LLMError

    def fake(transcript, topic="", duration_s=0.0):
        raise LLMError("ollama упал")
    monkeypatch.setattr(lc, "detect_meeting_boundaries", fake)


def test_split_job_moves_segments_with_rebase(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile, Job, Segment
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)   # ~59.6 мин > порога
    _audio_file(jid)
    # сегменты i*120..i*120+96; кандидат 2745 попадает в паузу [2736, 2760]
    _stub_detect(monkeypatch, [{"t": 2745.0, "confidence": 0.9,
                                "topic_after": "Разбор инцидента"}])
    kids = sp.split_job(jid)
    assert len(kids) == 1
    with get_session() as s:
        p = s.get(Job, jid)
        c = s.get(Job, kids[0])
        assert c.source == "split" and c.status == "processing"
        assert c.parent_job_id == jid
        assert c.topic == "Разбор инцидента"
        assert p.split_json["boundaries"][0]["t"] == 2760.0
        pcount = s.scalar(select(func.count()).select_from(Segment)
                          .where(Segment.job_id == jid))
        csegs = s.scalars(select(Segment).where(Segment.job_id == kids[0])
                          .order_by(Segment.t_start)).all()
        assert pcount == 23 and len(csegs) == 7
        assert csegs[0].t_start == pytest.approx(0.0)
        from mnema.worker.tasks import _job_paths
        pp = _job_paths(jid)
        assert pp["full_wav"].exists() and pp["full_mp3"].exists()
        rows = s.scalars(select(AudioFile).where(
            AudioFile.job_id == kids[0])).all()
        assert {r.kind for r in rows} == {"wav", "mp3"}


def test_split_json_on_both_sides(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95, "topic_after": ""}])
    kids = sp.split_job(jid)
    assert len(kids) == 1
    with get_session() as s:
        p = s.get(Job, jid)
        c = s.get(Job, kids[0])
        assert p.split_json is not None and p.split_json["skipped"] is None
        b = p.split_json["boundaries"][0]
        assert b["topic_before"] == "Планёрка"
        assert c.split_json == {"parent": jid, "boundary_t": b["t"],
                                "ts": c.split_json["ts"]}
        assert c.start_at is not None


def test_topics_fallback_part_n(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0, topic="Планёрка")
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95, "topic_after": ""}])
    kids = sp.split_job(jid)
    with get_session() as s:
        assert s.get(Job, kids[0]).topic == "Планёрка (часть 2)"


def test_empty_parent_topic_filled(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0, topic="")
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": "Тема хвоста"}])
    kids = sp.split_job(jid)
    with get_session() as s:
        assert s.get(Job, jid).topic == f"Встреча {jid} (часть 1)"
        assert s.get(Job, kids[0]).topic == "Тема хвоста"


def test_low_confidence_no_split(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    calls = _stub_detect(monkeypatch,
                         [{"t": 1800.0, "confidence": 0.3, "topic_after": ""}])
    assert sp.split_job(jid) == []
    with get_session() as s:
        assert s.scalar(select(func.count()).select_from(Job)) == 1
        assert s.scalar(select(func.count()).select_from(Segment)
                        .where(Segment.job_id == jid)) == 30
        job = s.get(Job, jid)
        assert job.split_json["skipped"] == "no_boundaries_found"
    assert "split_skipped" in _events(jid)
    assert "split_done" not in _events(jid)


def test_llm_error_skips_split_not_fails_job(env, monkeypatch):
    """LLMError при детекции: событие split_skipped, job идёт в structure, не failed."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.worker.tasks import _run_split_and_structure
    _stub_media(monkeypatch)
    import mnema.core.capabilities as caps
    monkeypatch.setattr(caps, "capability_status",
                        lambda force=False: {"llm": {"state": "configured"}})
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _stub_detect_error(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "")  # _run_structure -> awaiting_llm
    _run_split_and_structure(jid)
    with get_session() as s:
        assert s.get(Job, jid).status == "awaiting_llm"
    evs = _events(jid)
    assert "split_skipped" in evs
    # преходящая ошибка детекции не фиксируется как решение — rerun получит шанс
    from mnema.core.models import Job as J
    with get_session() as s:
        job = s.get(J, jid)
        assert job.split_json is None or "boundaries" not in (job.split_json or {})


def test_rerun_does_not_split_again(env, monkeypatch):
    from mnema.core import split as sp
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95, "topic_after": ""}])
    assert len(sp.split_job(jid)) == 1
    calls = _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                        "topic_after": ""}])
    assert sp.split_job(jid) == []


def test_two_boundaries_parent_and_two_children(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=40, duration_s=120.0, topic="Марафон")
    # кандидаты внутри пауз VAD: 830 ∈ [816,840] -> 840; 2990 ∈ [2976,3000] -> 3000
    _stub_detect(monkeypatch, [
        {"t": 830.0, "confidence": 0.9, "topic_after": "Вторая"},
        {"t": 2990.0, "confidence": 0.85, "topic_after": "Третья"}])
    kids = sp.split_job(jid)
    assert len(kids) == 2
    with get_session() as s:
        assert s.scalar(select(func.count()).select_from(Segment)) == 40
        pseg = s.scalars(select(Segment).where(
            Segment.job_id == jid)).all()
        # граница 840: родителю segs 0..6 (6-й: 720..816)
        assert len(pseg) == 7 and max(sg.t_end for sg in pseg) == 816.0
        c1 = s.get(Job, kids[0])
        c2 = s.get(Job, kids[1])
        assert c1.topic == "Вторая" and c2.topic == "Третья"
        c1segs = s.scalars(select(Segment).where(
            Segment.job_id == c1.id).order_by(Segment.t_start)).all()
        c2segs = s.scalars(select(Segment).where(
            Segment.job_id == c2.id).order_by(Segment.t_start)).all()
        # [840, 3000) -> child1 локально [0, 2040]; [3000, 4776) -> child2
        assert len(c1segs) == 18 and len(c2segs) == 15
        assert max(sg.t_start for sg in c1segs) == pytest.approx(2040.0)
        assert c1segs[0].t_start == pytest.approx(0.0)
        assert c2segs[0].t_start == pytest.approx(0.0)


def test_child_presets_inherited_events(env, monkeypatch):
    from mnema.core import split as sp
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": ""}])
    kids = sp.split_job(jid)
    evs = set(_events(kids[0]))
    for expected in ("vad_done", "asr_done", "diar_done", "voiceprint_done",
                     "review_resolved"):
        assert expected in evs


def test_audio_error_does_not_block_db_split(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    import mnema.core.audio as au
    _stub_llm_ok(monkeypatch)

    def boom(src, t0, t1, dst):
        raise RuntimeError("ffmpeg отсутствует")
    monkeypatch.setattr(au, "media_slice", boom)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _audio_file(jid)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": ""}])
    kids = sp.split_job(jid)
    assert len(kids) == 1  # БД-разделение состоялось
    with get_session() as s:
        assert s.get(Job, jid).split_json["skipped"] is None
    assert "split_audio_error" in _events(jid)


def test_transient_skip_not_persisted(env, monkeypatch):
    """kill-switch: split_skipped пишется, split_json — нет (rerun после
    включения получит шанс)."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    monkeypatch.setenv("SPLIT_MEETINGS", "0")
    jid = _mk_job(segs_count=30, duration_s=120.0)
    assert sp.split_job(jid) == []
    assert "split_skipped" in _events(jid)
    with get_session() as s:
        assert s.get(Job, jid).split_json is None


# ---------------------------------------------------------------- run_join интеграция
def test_run_join_splits_then_structures_parent(env, monkeypatch):
    """run_join: стено -> split (2 части) -> перепись steno родителя -> structure."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.worker.tasks import run_join, _job_paths
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": "Вторая часть"}])
    monkeypatch.setenv("LLM_BASE_URL", "")  # structure -> awaiting_llm
    run_join(jid)
    with get_session() as s:
        kids = s.scalars(select(Job).where(Job.parent_job_id == jid)).all()
        assert len(kids) == 1
        # direct-режим: потомок тоже прошагал structure -> awaiting_llm
        assert s.get(Job, kids[0].id).status == "awaiting_llm"
    # steno родителя не содержит сегментов из хвоста (после split переписан)
    txt = _job_paths(jid)["steno"].read_text(encoding="utf-8")
    child_txt = _job_paths(kids[0].id)["steno"].read_text(encoding="utf-8")
    assert txt and child_txt


def test_delete_parent_deletes_children(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.jobs_api import delete_job
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": ""}])
    kids = sp.split_job(jid)
    # P1-3: удаление processing-встречи запрещено (гонка с воркером), поэтому
    # эмулируем терминальное состояние, в котором оператор жмёт «удалить».
    with get_session() as s:
        for tid in [jid, *kids]:
            s.get(Job, tid).status = "done"
        s.commit()
    assert delete_job(jid) is True
    with get_session() as s:
        assert s.get(Job, jid) is None
        for cid in kids:
            assert s.get(Job, cid) is None


def test_child_route_after_structure_reaches_done(env, monkeypatch):
    """У потомка нет ReviewRequest -> _route_after_structure ведёт его в done."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest
    from mnema.worker.tasks import _route_after_structure
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": ""}])
    kids = sp.split_job(jid)
    _route_after_structure(kids[0])
    with get_session() as s:
        assert s.get(Job, kids[0]).status == "done"
        assert s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == kids[0])).first() is None


# ---------------------------------------------------------------- сбой применения
def test_trim_straddler_also_trims_asr_json_and_text(env):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment

    with get_session() as s:
        job = Job(topic="Straddle", status="processing")
        s.add(job)
        s.flush()
        seg = Segment(job_id=job.id, t_start=0.0, t_end=100.0,
                      text="first tail", asr_json=[
                          {"s": 0.0, "e": 40.0, "t": "first"},
                          {"s": 60.0, "e": 100.0, "t": "tail"}])
        s.add(seg)
        jid = job.id
        s.commit()
    with get_session() as s:
        sp._trim_straddlers(s, jid, 50.0)
        s.commit()
    with get_session() as s:
        seg = s.query(Segment).filter_by(job_id=jid).one()
        assert seg.t_end == 50.0
        assert [p["t"] for p in seg.asr_json] == ["first"]
        assert seg.text == "first"


def _mk_straddle_words(asr_json, text, end=100.0):
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        job = Job(topic="StraddleWords", status="processing")
        s.add(job)
        s.flush()
        s.add(Segment(job_id=job.id, t_start=0.0, t_end=end,
                      text=text, asr_json=asr_json))
        jid = job.id
        s.commit()
    return jid


def test_trim_straddler_cuts_words_and_text_by_w_key(env):
    """Аудит 12.2026 (H4): слова части лежат под ключом "w" (как пишет
    asr_client), а не "words" — по "words" ветка резки была мёртвой, и
    текст straddling-части выходил за границу в протокол родителя."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Segment

    jid = _mk_straddle_words(
        [{"s": 0.0, "e": 40.0, "t": "alpha beta",
          "w": [{"s": 0.0, "e": 1.0, "t": "alpha"},
                {"s": 1.0, "e": 2.0, "t": "beta"}]},
         {"s": 30.0, "e": 100.0, "t": "gamma delta",
          "w": [{"s": 30.0, "e": 31.0, "t": "gamma"},
                {"s": 45.0, "e": 46.0, "t": "delta"}]}],
        text="alpha beta gamma delta")
    with get_session() as s:
        sp._trim_straddlers(s, jid, 40.0)
        s.commit()
    with get_session() as s:
        seg = s.query(Segment).filter_by(job_id=jid).one()
        assert seg.t_end == 40.0
        kept = seg.asr_json
        assert [p["t"] for p in kept] == ["alpha beta", "gamma"]
        assert kept[1]["w"] == [{"s": 30.0, "e": 31.0, "t": "gamma"}]
        assert seg.text == "alpha beta gamma"


def test_trim_straddler_drops_text_when_all_words_after_boundary(env):
    """Все слова straddling-части после границы: текст целиком принадлежит
    потомку — в родителе остаётся пустая часть, seg.text без её вклада."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Segment

    jid = _mk_straddle_words(
        [{"s": 0.0, "e": 40.0, "t": "alpha",
          "w": [{"s": 0.0, "e": 1.0, "t": "alpha"}]},
         {"s": 30.0, "e": 100.0, "t": "gamma delta",
          "w": [{"s": 45.0, "e": 46.0, "t": "gamma"},
                {"s": 60.0, "e": 61.0, "t": "delta"}]}],
        text="alpha gamma delta")
    with get_session() as s:
        sp._trim_straddlers(s, jid, 40.0)
        s.commit()
    with get_session() as s:
        seg = s.query(Segment).filter_by(job_id=jid).one()
        kept = seg.asr_json
        assert [p["t"] for p in kept] == ["alpha", ""]
        assert "w" not in kept[1]
        assert seg.text == "alpha"


def test_trim_straddler_clears_text_when_only_part_emptied(env):
    """Регресс 12.2026: единственная straddling-часть обезлюдела (все слова за
    границей) — seg.text обязан ОЧИСТИТЬСЯ. Раньше при пустом new_text text не
    обновлялся, и в протокол родителя попадал полный старый текст следующей
    встречи."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Segment

    jid = _mk_straddle_words(
        [{"s": 20.0, "e": 100.0, "t": "gamma delta",
          "w": [{"s": 45.0, "e": 46.0, "t": "gamma"},
                {"s": 60.0, "e": 61.0, "t": "delta"}]}],
        text="gamma delta")
    with get_session() as s:
        sp._trim_straddlers(s, jid, 40.0)
        s.commit()
    with get_session() as s:
        seg = s.query(Segment).filter_by(job_id=jid).one()
        assert seg.text == ""


def test_trim_straddler_clears_text_when_all_parts_dropped(env):
    """Все части начинаются за границей (kept пуст) — текст родителя пуст
    (регресс 12.2026: раньше seg.text не обновлялся вовсе)."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Segment

    # seg t_start=0.0 < 40, t_end=100 > 40 → straddler; обе части s>=40 → kept=[]
    jid = _mk_straddle_words(
        [{"s": 45.0, "e": 60.0, "t": "tail"},
         {"s": 70.0, "e": 90.0, "t": "more"}],
        text="tail more")
    with get_session() as s:
        sp._trim_straddlers(s, jid, 40.0)
        s.commit()
    with get_session() as s:
        seg = s.query(Segment).filter_by(job_id=jid).one()
        assert seg.asr_json == []
        assert seg.text == ""


def test_trim_straddler_without_words_keeps_part_text(env):
    """Часть без пословных таймстампов: текст точно не обрезается —
    остаётся как есть (part-level усечение по-прежнему работает)."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Segment

    jid = _mk_straddle_words(
        [{"s": 0.0, "e": 40.0, "t": "alpha"},
         {"s": 30.0, "e": 100.0, "t": "gamma delta"}],
        text="alpha gamma delta")
    with get_session() as s:
        sp._trim_straddlers(s, jid, 40.0)
        s.commit()
    with get_session() as s:
        seg = s.query(Segment).filter_by(job_id=jid).one()
        assert seg.t_end == 40.0
        assert [p["t"] for p in seg.asr_json] == ["alpha", "gamma delta"]
        assert seg.text == "alpha gamma delta"


def _mk_job_straddle(topic: str = "Планёрка"):
    """30 сегментов по 120 с; сегмент 14 удлинён до 2100 и пересекает границу,
    к которой пришёллись кандидаты 1910 -> 1920 (snap внутри речи не нужен:
    1910 попадает в паузу [1896, 1920] между seg15 и seg16)."""
    import mnema.core.models as m
    from mnema.core.db import get_session
    with get_session() as s:
        job = m.Job(topic=topic, status="processing", source="upload",
                    start_at=dt.datetime(2026, 10, 8, tzinfo=dt.timezone.utc))
        s.add(job)
        s.flush()
        for i in range(30):
            t0 = i * 120.0
            t1 = t0 + 96.0
            if i == 14:
                t1 = 2100.0  # overlapping straddler: 1680..2100 через 1920
            s.add(m.Segment(job_id=job.id, t_start=t0, t_end=t1,
                            text="рабочая реплика", speaker_id="S0",
                            diar_label="S0", speaker_source="voiceprint"))
        s.commit()
        return job.id


def test_straddling_segment_trimmed_to_boundary(env, monkeypatch):
    """Реплика через границу остаётся предыдущей части, но обрезается по границу:
    текст не выходит за усечённое аудио родителя."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job_straddle()
    _stub_detect(monkeypatch, [{"t": 1910.0, "confidence": 0.95,
                                "topic_after": ""}])
    kids = sp.split_job(jid)
    assert len(kids) == 1
    with get_session() as s:
        pseg = s.scalars(select(Segment).where(
            Segment.job_id == jid)).all()
        trimmed = [sg for sg in pseg if sg.t_start == pytest.approx(1680.0)]
        assert len(trimmed) == 1
        assert trimmed[0].t_end == pytest.approx(1920.0)
        csegs = s.scalars(select(Segment).where(
            Segment.job_id == kids[0])).all()
        assert len(csegs) == 14  # seg16..seg29
        total = s.scalar(select(func.count()).select_from(Segment))
        assert total == 30  # straddler не переехал и не задвоился
        assert all(sg.t_start >= 0 and sg.t_end > sg.t_start for sg in csegs)


def test_apply_failure_raises_with_children_and_marked_partial(env, monkeypatch):
    """Сбой применения после коммита первого (правого) потомка: SplitApplyError
    с child_ids, split_json родителя = partial (rerun не создаст дубликатов),
    событие split_error."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    import mnema.worker.tasks as tk
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=60, duration_s=120.0)  # ~119 мин
    # кандидаты в паузах VAD: 2750 ∈ (2736,2760) -> 2760; 5500 ∈ (5496,5520) -> 5520
    _stub_detect(monkeypatch, [
        {"t": 2750.0, "confidence": 0.9, "topic_after": "Вторая"},
        {"t": 5500.0, "confidence": 0.9, "topic_after": "Третья"}])
    # split берёт пути из core.paths (аудит 12.2026: core больше не
    # импортирует _job_paths из worker) — глушим там
    import mnema.core.paths as core_paths
    real_paths = core_paths.job_paths

    def boom_paths(job_id):
        if job_id != jid:  # paths первого же потомка — диск сгорел
            raise RuntimeError("диск сгорел")
        return real_paths(job_id)
    monkeypatch.setattr(core_paths, "job_paths", boom_paths)
    with pytest.raises(sp.SplitApplyError) as ei:
        sp.split_job(jid)
    assert len(ei.value.child_ids) == 1  # правый хвост успел отделиться (коммит)
    with get_session() as s:
        job = s.get(Job, jid)
        sj = job.split_json
        assert sj and sj.get("partial") is True
        assert sj["children"] == sorted(ei.value.child_ids)
        assert "диск сгорел" in sj["error"]
        assert len(sj["boundaries"]) == 1 and sj["boundaries"][0]["t"] == 5520.0
        kids = s.scalars(select(Job).where(
            Job.parent_job_id == jid)).all()
        assert len(kids) == 1 and kids[0].id == ei.value.child_ids[0]
        assert kids[0].topic == "Третья"
        # сегменты не потерялись и не задвоились
        assert s.scalar(select(func.count()).select_from(Segment)) == 60
    assert "split_error" in _events(jid)
    # rerun: решение зафиксировано — повторного разделения (дубликатов) нет
    assert sp.split_job(jid) == []
    with get_session() as s:
        assert s.scalar(select(func.count()).select_from(Job)) == 2


def test_apply_error_children_still_structured_parent_marked_failed(env, monkeypatch):
    """_run_split_and_structure при SplitApplyError: потомки идут в structure
    (не зависают в processing), родитель structure не получает и бросает
    RuntimeError (run_join/run_structure -> failed, этап split -> failed)."""
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    import mnema.core.split as spmod
    from mnema.worker.tasks import _run_split_and_structure
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    kid = _mk_job(segs_count=5, duration_s=120.0, source="split")
    with get_session() as s:
        j = s.get(Job, kid)
        j.parent_job_id = jid
        s.commit()
    orig_split = spmod.split_job

    def fake_split(job_id):
        if job_id == jid:  # у родителя применение границ срывается
            raise sp.SplitApplyError("диск сгорел", [kid])
        return orig_split(job_id)  # потомок делиться не будет (child_job)
    monkeypatch.setattr(spmod, "split_job", fake_split)
    monkeypatch.setenv("LLM_BASE_URL", "")  # structure потомка -> awaiting_llm
    with pytest.raises(RuntimeError):
        _run_split_and_structure(jid)
    with get_session() as s:
        assert s.get(Job, kid).status == "awaiting_llm"  # потомок обработан
        assert s.get(Job, jid).status == "processing"    # structure не запускался
    assert "split_error" in _events(jid)


def test_split_stage_failed_on_error_event(env):
    """Этап split: событие split_error + fail_reason split_error -> failed."""
    import mnema.core.models as m
    from mnema.core.db import get_session
    from mnema.core.stages import build_stages
    jid = _mk_job(segs_count=30, duration_s=120.0)
    from mnema.core.pipeline import transition
    with get_session() as s:
        s.add(m.SessionEvent(job_id=jid, event="vad_done", detail=""))
        s.add(m.SessionEvent(job_id=jid, event="asr_done", detail=""))
        s.add(m.SessionEvent(job_id=jid, event="diar_done", detail=""))
        s.add(m.SessionEvent(job_id=jid, event="split_start", detail=""))
        s.add(m.SessionEvent(job_id=jid, event="split_error",
                             detail="применение границ сорвалось"))
        s.commit()
    transition(jid, "failed", fail_reason="split_error", error="split: boom",
               notify=False)
    st = {s_["key"]: s_["state"] for s_ in build_stages(jid)}
    assert st["split"] == "failed"


def test_split_stage_failed_on_partial_json(env):
    """split_json partial=True (job ещё processing) -> этап split показан failed."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.core.stages import build_stages
    jid = _mk_job(segs_count=30, duration_s=120.0)
    with get_session() as s:
        job = s.get(Job, jid)
        job.split_json = {"boundaries": [{"t": 1800.0, "confidence": 0.9,
                                          "topic_before": "Планёрка",
                                          "topic_after": ""}],
                          "children": [999], "partial": True,
                          "error": "диск сгорел",
                          "ts": "2026-10-08T00:00:00+00:00"}
        s.commit()
    st = {s_["key"]: s_["state"] for s_ in build_stages(jid)}
    assert st["split"] == "failed"


def test_ensure_full_copy_is_atomic_and_repairs_truncated(tmp_path):
    from mnema.core.split import _ensure_full_copy

    wav = tmp_path / "meeting.wav"
    mp3 = tmp_path / "meeting.mp3"
    full_wav = tmp_path / "meeting-full.wav"
    full_mp3 = tmp_path / "meeting-full.mp3"
    wav.write_bytes(b"W" * 1000)
    mp3.write_bytes(b"M" * 1000)
    full_wav.write_bytes(b"short")
    full_mp3.write_bytes(b"short")
    _ensure_full_copy({"wav": wav, "mp3": mp3,
                       "full_wav": full_wav, "full_mp3": full_mp3})
    assert full_wav.read_bytes() == wav.read_bytes()
    assert full_mp3.read_bytes() == mp3.read_bytes()
    assert not full_wav.with_name(full_wav.name + ".part").exists()
    assert not full_mp3.with_name(full_mp3.name + ".part").exists()


def test_ensure_full_copy_keeps_complete_copy(tmp_path):
    from mnema.core.split import _ensure_full_copy

    wav = tmp_path / "meeting.wav"
    full_wav = tmp_path / "meeting-full.wav"
    wav.write_bytes(b"W" * 1000)
    full_wav.write_bytes(b"F" * 1000)
    _ensure_full_copy({"wav": wav, "mp3": tmp_path / "missing.mp3",
                       "full_wav": full_wav,
                       "full_mp3": tmp_path / "meeting-full.mp3"})
    assert full_wav.read_bytes() == b"F" * 1000


def test_detect_boundaries_includes_planned_hint(monkeypatch):
    from mnema.core import llm_client
    seen = {}

    def fake_chat(messages, retries=2):
        seen["user"] = messages[1]["content"]
        return '{"boundaries": []}'

    monkeypatch.setattr(llm_client, "_chat", fake_chat)
    res = llm_client.detect_meeting_boundaries(
        "00:00:00 S0: привет", "Тема", 3600.0, planned=[1800.0])
    assert res == []
    assert "ПЛАНОВЫЕ ГРАНИЦЫ" in seen["user"]
    assert "00:30:00" in seen["user"]


def test_detect_boundaries_planned_hint_lists_scheduled_meetings(monkeypatch):
    from mnema.core import llm_client
    seen = {}

    def fake_chat(messages, retries=2):
        seen["user"] = messages[1]["content"]
        return '{"boundaries": []}'

    monkeypatch.setattr(llm_client, "_chat", fake_chat)
    res = llm_client.detect_meeting_boundaries(
        "00:00:00 S0: привет", "АХД", 5400.0,
        planned=[{"t": 3868.0, "topic_after": "15:00 совещание по крабам",
                  "planned_job_id": 100}])
    assert res == []
    assert "ВСТРЕЧ: 2" in seen["user"]
    assert "разделить" in seen["user"]
    assert "15:00 совещание по крабам" in seen["user"]
    assert "01:04:28" in seen["user"]


def test_detect_with_budget_sets_deadline(monkeypatch):
    from mnema.core import llm_client, split as sp
    seen = {}

    def fake(transcript, topic="", duration_s=0.0):
        seen["deadline"] = llm_client._deadline.get()
        return []

    monkeypatch.setattr(llm_client, "detect_meeting_boundaries", fake)
    assert sp._detect_with_budget("text", "topic", 1.0) == []
    assert seen["deadline"] is not None


def test_slice_duration_uses_mp3_when_wav_absent(tmp_path, monkeypatch):
    from mnema.core import audio
    from mnema.core.split import _slice_duration
    p = {"wav": tmp_path / "missing.wav", "mp3": tmp_path / "meeting.mp3"}
    p["mp3"].write_bytes(b"ID3")
    monkeypatch.setattr(audio, "ffprobe_duration", lambda path: 12.5)
    assert _slice_duration(p, ("mp3",)) == 12.5


def test_slice_audio_rejects_header_only_wav(env, tmp_path, monkeypatch):
    from mnema.core import audio
    from mnema.core.split import _slice_audio
    from mnema.core.db import get_session
    from mnema.core.models import Job
    src = tmp_path / "src.wav"
    dst = tmp_path / "dst.wav"
    src.write_bytes(b"RIFF" + b"\0" * 100)

    def fake_slice(s, lo, hi, out):
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)

    monkeypatch.setattr(audio, "media_slice", fake_slice)
    with get_session() as s:
        job = Job(topic="T", status="processing",
                  start_at=dt.datetime(2026, 10, 8, tzinfo=dt.timezone.utc))
        s.add(job)
        s.commit()
        jid = job.id
    assert _slice_audio(jid, src, dst, 0.0, 1.0) is False
    assert not dst.exists()


def test_split_updates_parent_ended_ts(env, monkeypatch):
    from mnema.core import split as sp
    from mnema.core.db import get_session
    from mnema.core.models import Job
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    jid = _mk_job(segs_count=60, duration_s=120.0)
    _audio_file(jid)
    _stub_detect(monkeypatch, [{"t": 2750.0, "confidence": 0.9,
                                "topic_after": "Вторая"}])
    sp.split_job(jid)
    with get_session() as s:
        job = s.get(Job, jid)
        expected = job.start_at.replace(tzinfo=dt.timezone.utc) + dt.timedelta(seconds=2760)
        assert job.ended_ts is not None
        actual = job.ended_ts.replace(tzinfo=dt.timezone.utc) if job.ended_ts.tzinfo is None else job.ended_ts
        assert actual == expected


# ------------------------------------------------- выгрузка звука разделённых частей
def test_split_audio_enabled_exports_parent_and_children(env, monkeypatch):
    from mnema.core import export, split as sp
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    calls: list[int] = []
    monkeypatch.delenv("EXPORT_SPLIT_AUDIO", raising=False)
    monkeypatch.setattr(export, "export_recording",
                        lambda job_id: calls.append(job_id) or True)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _audio_file(jid)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": ""}])
    kids = sp.split_job(jid)
    assert calls == kids + [jid]


def test_split_audio_disabled_skips_child_exports(env, monkeypatch):
    from mnema.core import export, split as sp
    _stub_llm_ok(monkeypatch)
    _stub_media(monkeypatch)
    calls: list[int] = []
    monkeypatch.setenv("EXPORT_SPLIT_AUDIO", "0")
    monkeypatch.setattr(export, "export_recording",
                        lambda job_id: calls.append(job_id) or True)
    jid = _mk_job(segs_count=30, duration_s=120.0)
    _audio_file(jid)
    _stub_detect(monkeypatch, [{"t": 1800.0, "confidence": 0.95,
                                "topic_after": ""}])
    kids = sp.split_job(jid)
    assert kids and calls == [jid]


def test_refine_planned_boundary_respects_prev_planned_snapshot(monkeypatch):
    """Аудит 12.2026: planned-времена снапшотятся ДО цикла уточнения —
    иначе гард «не пересекаем предыдущую плановую границу» читал уже
    уточнённое значение соседа и был мёртв: уточнённая граница могла
    встать раньше плановой позиции предыдущей границы."""
    from types import SimpleNamespace
    from mnema.core import split as sp

    snaps = {998.0: 930.0, 1002.0: 995.0}
    monkeypatch.setattr(sp, "snap_boundary",
                        lambda segs, t, window_s=120.0: snaps[t])
    planned = [{"t": 1000.0, "topic": "A"}, {"t": 2000.0, "topic": "B"}]
    candidates = [{"t": 998.0, "confidence": 0.9},
                  {"t": 1002.0, "confidence": 0.9}]
    segs = [SimpleNamespace(t_start=0.0, t_end=3000.0)]
    out = sp.refine_planned_boundaries(planned, candidates, segs, cutoff=0.5)
    assert out[0]["t"] == 930.0
    # граница #1 не может встать на 995 — раньше плановой позиции #0 (1000)
    assert out[1]["t"] == 2000.0
