"""Пустой ASR/VAD не должен превращаться в «успешный» пустой протокол."""
import datetime as dt
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


def _mkjob():
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic="Empty", status="processing",
                start_at=dt.datetime.now(dt.timezone.utc))
        s.add(j)
        s.commit()
        return j.id


def test_asr_empty_result_raises():
    from mnema.worker.tasks import _ensure_asr_text
    with pytest.raises(RuntimeError, match="не распознал"):
        _ensure_asr_text([{"text": ""}, {"text": "  "}])


def test_asr_nonempty_result_is_ok():
    from mnema.worker.tasks import _ensure_asr_text
    _ensure_asr_text([{"text": "привет"}, {"text": ""}])


def test_faster_whisper_unavailable_raises(monkeypatch, tmp_path):
    from mnema.core import asr_client
    monkeypatch.setattr(asr_client, "_whisper_model", lambda: None)
    wav = tmp_path / "meeting.wav"
    wav.write_bytes(b"RIFF" + b"\0" * 100)
    with pytest.raises(RuntimeError, match="unavailable"):
        asr_client._faster_whisper_transcribe(wav, [{"t_start": 0, "t_end": 1}])


def test_prep_without_audio_raises(db):
    from mnema.worker.tasks import run_prep
    jid = _mkjob()
    with pytest.raises(RuntimeError, match="аудио"):
        run_prep(jid)


def test_prep_zero_vad_segments_raises(db, monkeypatch):
    from mnema.core import vad
    from mnema.worker import tasks
    jid = _mkjob()
    job_dir = Path(db) / "jobs" / str(jid)
    job_dir.mkdir(parents=True)
    (job_dir / "meeting.wav").write_bytes(b"RIFF" + b"\0" * 100)
    monkeypatch.setattr(vad, "segment_speech", lambda wav: [])
    with pytest.raises(RuntimeError, match="VAD"):
        tasks.run_prep(jid)


def test_ensure_mp3_rebuilds_truncated_file(tmp_path, monkeypatch):
    from mnema.core import audio
    from mnema.worker import tasks

    wav = tmp_path / "meeting.wav"
    mp3 = tmp_path / "meeting.mp3"
    raw = tmp_path / "raw.webm"
    wav.write_bytes(b"RIFF" + b"\0" * 100)
    mp3.write_bytes(b"broken")
    raw.write_bytes(b"webm")

    monkeypatch.setattr(audio, "wav_duration_s", lambda p: 100.0)
    monkeypatch.setattr(audio, "ffprobe_duration", lambda p: 1.0)
    called = []

    def fake_webm(src, dst):
        called.append(src)
        dst.write_bytes(b"good")
        return True

    monkeypatch.setattr(audio, "webm_to_mp3", fake_webm)
    tasks._ensure_mp3({"wav": wav, "mp3": mp3}, raw)
    assert called == [raw]
    assert mp3.read_bytes() == b"good"


def test_ensure_mp3_keeps_complete_file(tmp_path, monkeypatch):
    from mnema.core import audio
    from mnema.worker import tasks

    wav = tmp_path / "meeting.wav"
    mp3 = tmp_path / "meeting.mp3"
    raw = tmp_path / "raw.webm"
    wav.write_bytes(b"RIFF" + b"\0" * 100)
    mp3.write_bytes(b"good")
    raw.write_bytes(b"webm")
    monkeypatch.setattr(audio, "wav_duration_s", lambda p: 100.0)
    monkeypatch.setattr(audio, "ffprobe_duration", lambda p: 100.0)
    tasks._ensure_mp3({"wav": wav, "mp3": mp3}, raw)
    assert mp3.read_bytes() == b"good"


def test_is_split_parent_detects_boundaries():
    from types import SimpleNamespace
    from mnema.worker.tasks import _is_split_parent
    assert _is_split_parent(SimpleNamespace(
        parent_job_id=None, split_json={"boundaries": [{"t": 1}]})) is True
    assert _is_split_parent(SimpleNamespace(
        parent_job_id=None, split_json={"skipped": "x"})) is False
    assert _is_split_parent(SimpleNamespace(
        parent_job_id=5, split_json={"boundaries": [{"t": 1}]})) is False


def test_prepare_wav_does_not_restore_split_parent(db, monkeypatch):
    from mnema.core import audio
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.worker import tasks

    jid = _mkjob()
    with get_session() as s:
        job = s.get(Job, jid)
        job.split_json = {"boundaries": [{"t": 60.0}]}
        s.commit()
    p = tasks._job_paths(jid)
    p["dir"].mkdir(parents=True, exist_ok=True)
    p["wav"].write_bytes(b"RIFF" + b"\0" * 100)
    p["dir"].joinpath("raw.webm").write_bytes(b"webm")
    monkeypatch.setattr(audio, "webm_to_mp3", lambda src, dst: False)
    monkeypatch.setattr(tasks, "_wav_to_mp3", lambda pp: False)

    tasks._prepare_wav(jid, p)
    assert p["wav"].read_bytes() == b"RIFF" + b"\0" * 100


def test_prepare_wav_split_parent_without_wav_fails(db):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from mnema.worker import tasks

    jid = _mkjob()
    with get_session() as s:
        job = s.get(Job, jid)
        job.split_json = {"boundaries": [{"t": 60.0}]}
        s.commit()
    p = tasks._job_paths(jid)
    p["dir"].mkdir(parents=True, exist_ok=True)
    p["dir"].joinpath("raw.webm").write_bytes(b"webm")
    with pytest.raises(RuntimeError, match="разделённой"):
        tasks._prepare_wav(jid, p)
