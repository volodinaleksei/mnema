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


def _mkjob(source=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic="Empty", status="processing",
                start_at=dt.datetime.now(dt.timezone.utc))
        if source:
            j.source = source
        s.add(j)
        s.commit()
        return j.id


def test_asr_empty_result_raises():
    from mnema.worker.tasks import TaskFailure, _ensure_asr_text
    with pytest.raises(TaskFailure, match="не распознал") as e:
        _ensure_asr_text([{"text": ""}, {"text": "  "}])
    assert e.value.code == "asr_error"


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
    from mnema.worker.tasks import TaskFailure, run_prep
    jid = _mkjob()
    with pytest.raises(TaskFailure, match="аудио") as e:
        run_prep(jid)
    assert e.value.code == "recording_lost"


def test_prep_without_audio_upload_raises_upload_failed(db):
    """Архивная загрузка без аудио: код upload_failed, а не recording_lost
    (иначе письмо советует проверять web-bot/zoom для загруженного архива)."""
    from mnema.worker.tasks import TaskFailure, run_prep
    jid = _mkjob(source="upload")
    with pytest.raises(TaskFailure, match="архивной загрузки") as e:
        run_prep(jid)
    assert e.value.code == "upload_failed"


def test_prep_clears_stale_failure_events(db, monkeypatch):
    """Повторный prep убирает события прошлого сбоя (silent_meeting и т.п.):
    иначе stages._pick показал бы старый silent_meeting вместо нового
    processing_error при следующей ошибке."""
    from mnema.core import vad
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker import tasks
    jid = _mkjob()
    job_dir = Path(db) / "jobs" / str(jid)
    job_dir.mkdir(parents=True)
    (job_dir / "meeting.wav").write_bytes(b"RIFF" + b"\0" * 100)
    with get_session() as s:
        for ev in ("silent_meeting", "processing_error", "asr_error",
                   "recording_lost"):
            s.add(SessionEvent(job_id=jid, event=ev, detail="прошлый сбой"))
        s.commit()
    monkeypatch.setattr(vad, "segment_speech",
                        lambda wav: [{"t_start": 0.0, "t_end": 1.0}])
    tasks.run_prep(jid)
    with get_session() as s:
        evs = [e.event for e in s.query(SessionEvent).filter_by(job_id=jid).all()]
    for stale in ("silent_meeting", "processing_error", "asr_error",
                  "recording_lost"):
        assert stale not in evs
    assert "vad_done" in evs


def test_prep_clears_stale_pipeline_events(db, monkeypatch):
    """Регресс 12.2026 (гонка H3 на rerun): при повторном прогоне старые
    asr_done/phrase_resort_wait обязаны удалиться ДО пересоздания сегментов,
    иначе _asr_committed примет старое событие за свежее и resort молча
    пропустится по пустому asr_json. Пользовательские записи журнала
    (created) не трогаем."""
    from mnema.core import vad
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker import tasks
    jid = _mkjob()
    job_dir = Path(db) / "jobs" / str(jid)
    job_dir.mkdir(parents=True)
    (job_dir / "meeting.wav").write_bytes(b"RIFF" + b"\0" * 100)
    with get_session() as s:
        s.add(SessionEvent(job_id=jid, event="asr_done", detail="прошлый прогон"))
        s.add(SessionEvent(job_id=jid, event="phrase_resort_wait"))
        s.add(SessionEvent(job_id=jid, event="created", detail="создал: api"))
        s.commit()
    monkeypatch.setattr(vad, "segment_speech",
                        lambda wav: [{"t_start": 0.0, "t_end": 1.0}])
    tasks.run_prep(jid)
    with get_session() as s:
        evs = [e.event for e in s.query(SessionEvent).filter_by(job_id=jid).all()]
    assert "asr_done" not in evs
    assert "phrase_resort_wait" not in evs
    assert "created" in evs      # пользовательский журнал сохранён
    assert "vad_done" in evs     # свежий цикл


def test_prep_zero_vad_segments_raises(db, monkeypatch):
    """Тишина в совещании: 0 сегментов VAD на непустом аудио — причина
    silent_meeting (job 86), а не безликий processing_error."""
    from mnema.core import vad
    from mnema.worker import tasks
    jid = _mkjob()
    job_dir = Path(db) / "jobs" / str(jid)
    job_dir.mkdir(parents=True)
    (job_dir / "meeting.wav").write_bytes(b"RIFF" + b"\0" * 100)
    monkeypatch.setattr(vad, "segment_speech", lambda wav: [])
    with pytest.raises(tasks.TaskFailure, match="VAD") as e:
        tasks.run_prep(jid)
    assert e.value.code == "silent_meeting"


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


def test_run_asr_text_reports_partial(db, monkeypatch):
    """degraded-канал (аудит 12.2026): если кусок локального ASR не расшифрован,
    run_asr_text обязан написать asr_partial — молча обрезанная стенограмма не
    должна доходить до done без следа в журнале."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment, SessionEvent
    from mnema.worker import tasks
    jid = _mkjob()
    job_dir = Path(db) / "jobs" / str(jid)
    job_dir.mkdir(parents=True)
    (job_dir / "meeting.wav").write_bytes(b"RIFF" + b"\0" * 100)
    with get_session() as s:
        s.add(Segment(job_id=jid, t_start=0.0, t_end=1.0, text="?"))
        s.commit()

    import mnema.core.asr_client as ac

    def fake(wav, vad, degraded, dropped):
        degraded.append(30.0)
        return [{"text": "pervaya", "lang": "ru", "confidence": None,
                 "parts": None}]

    monkeypatch.setattr(ac, "transcribe_segments", fake)
    tasks.run_asr_text(jid)
    with get_session() as s:
        evs = [(e.event, e.detail) for e in
               s.query(SessionEvent).filter_by(job_id=jid).all()]
    names = [e[0] for e in evs]
    assert "asr_partial" in names and "asr_done" in names
    assert any("не расшифровано" in (d or "") for _n, d in evs)


def test_run_asr_text_silent_on_segment_change_during_asr(db, monkeypatch):
    """Регресс аудита: результат ASR связывается со строками сегментов по
    id, захваченным ДО транскрибации. Если набор сегментов изменился,
    пока шла расшифровка (rerun prep пересоздал строки), устаревшая ветка
    обязана уйти молча: живой прогон пересоздаёт результат с нуля.
    Прежний raise валил job в failed(asr_error) вместо ожидания
    результата живого прогона (zip молча обрезал бы или смешал пары)."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment, SessionEvent
    from mnema.worker import tasks
    jid = _mkjob()
    job_dir = Path(db) / "jobs" / str(jid)
    job_dir.mkdir(parents=True)
    (job_dir / "meeting.wav").write_bytes(b"RIFF" + b"\0" * 100)
    with get_session() as s:
        s.add(Segment(job_id=jid, t_start=0.0, t_end=1.0, text="?"))
        s.add(Segment(job_id=jid, t_start=2.0, t_end=3.0, text="?"))
        s.commit()

    import mnema.core.asr_client as ac

    def fake(wav, vad, degraded, dropped):
        # параллельный prep пересоздал сегменты во время ASR
        with get_session() as s:
            s.query(Segment).filter(Segment.job_id == jid).delete()
            s.add(Segment(job_id=jid, t_start=0.0, t_end=1.0, text=""))
            s.commit()
        return [{"text": "one", "lang": "ru", "confidence": None},
                {"text": "two", "lang": "ru", "confidence": None}]

    monkeypatch.setattr(ac, "transcribe_segments", fake)
    tasks.run_asr_text(jid)  # не бросает: живой прогон перезапишет сам
    with get_session() as s:
        assert s.get(Job, jid).status == "processing"
        segs = s.query(Segment).filter(Segment.job_id == jid).all()
        assert all(seg.text == "" for seg in segs)
        evs = [e.event for e in s.query(SessionEvent)
               .filter_by(job_id=jid).all()]
        assert "asr_done" not in evs


def test_run_asr_text_skips_write_when_cancelled_during_asr(db, monkeypatch):
    """Пост-гард после транскрибации: гард статуса только на входе
    недостаточен — отмена, пришедшая ПОКА шла расшифровка, не должна
    записать text/asr_json в терминальную встречу."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment, SessionEvent
    from mnema.worker import tasks
    jid = _mkjob()
    job_dir = Path(db) / "jobs" / str(jid)
    job_dir.mkdir(parents=True)
    (job_dir / "meeting.wav").write_bytes(b"RIFF" + b"\0" * 100)
    with get_session() as s:
        s.add(Segment(job_id=jid, t_start=0.0, t_end=1.0, text="?"))
        s.add(Segment(job_id=jid, t_start=2.0, t_end=3.0, text="?"))
        s.commit()

    import mnema.core.asr_client as ac

    def fake(wav, vad, degraded, dropped):
        # встречу отменили, пока шла транскрибация
        with get_session() as s:
            s.get(Job, jid).status = "cancelled"
            s.commit()
        return [{"text": "one", "lang": "ru", "confidence": None},
                {"text": "two", "lang": "ru", "confidence": None}]

    monkeypatch.setattr(ac, "transcribe_segments", fake)
    tasks.run_asr_text(jid)  # не бросает и не пишет
    with get_session() as s:
        assert s.get(Job, jid).status == "cancelled"
        segs = s.query(Segment).filter(Segment.job_id == jid).all()
        assert all(seg.text == "?" for seg in segs)
        evs = [e.event for e in s.query(SessionEvent)
               .filter_by(job_id=jid).all()]
        assert "asr_done" not in evs
