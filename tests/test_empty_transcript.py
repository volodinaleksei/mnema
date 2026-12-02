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
