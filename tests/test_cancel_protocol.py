"""P2-8: отмена processing-job'а не даёт worker'у записать протокол.

cancel_job переводит processing в cancelled, но LLM-вызов в worker'е может
идти минутами. Перед дорогим вызовом и повторно перед записью файлов worker
обязан перечитать актуальный статус: отменённая (или удалённая) встреча не
получает md/docx/json, а cancelled не перезаписывается в done/awaiting_llm.
"""
import datetime as dt

import pytest
from sqlalchemy import create_engine, select, StaticPool

import os

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("EXPORT_DIR", "")
    yield tmp_path
    set_engine_for_test(None)


def _mkjob(status="processing", with_segments=True) -> int:
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        job = Job(topic="Отменяемая встреча", status=status, source="upload",
                  start_at=dt.datetime(2026, 12, 10, 10, 0,
                                       tzinfo=dt.timezone.utc))
        s.add(job)
        s.flush()
        if with_segments:
            s.add(Segment(job_id=job.id, t_start=0.0, t_end=3.0,
                          text="privet", speaker_id="S0", diar_label="S0"))
            s.add(Segment(job_id=job.id, t_start=4.0, t_end=7.0,
                          text="poka", speaker_id="S0", diar_label="S0"))
        s.commit()
        return job.id


def _fake_assemble(job, data, segs, out):
    """Не рендерим реальный md/docx: фиксируем только факт записи файлов."""
    out.mkdir(parents=True, exist_ok=True)
    md = out / "protocol.md"
    docx = out / "protocol.docx"
    md.write_text("md", encoding="utf-8")
    docx.write_text("docx", encoding="utf-8")
    return str(md), str(docx)


def _patch_llm(monkeypatch, impl):
    import mnema.core.llm_client as llm_client
    calls = []

    def wrapper(*a, **k):
        calls.append((a, k))
        return impl(*a, **k)

    monkeypatch.setattr(llm_client, "structure_transcript", wrapper)
    return calls


def _protocol_files(archive):
    return list(archive.rglob("protocol.*")) if archive.exists() else []


def _events(job_id):
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        return {e.event for e in s.scalars(
            select(SessionEvent).where(SessionEvent.job_id == job_id)).all()}


def test_cancelled_job_skips_llm_and_protocol(env, monkeypatch):
    """cancel_job из processing -> _build_protocol не зовёт LLM и не пишет."""
    from mnema.core.db import get_session
    from mnema.core.jobs_api import cancel_job
    from mnema.core.models import Job, Protocol
    from mnema.worker.tasks import _build_protocol

    jid = _mkjob()
    assert cancel_job(jid).status == "cancelled"
    calls = _patch_llm(monkeypatch, lambda *a, **k: {"summary": "не должно быть"})
    monkeypatch.setattr("mnema.core.protocol_md.assemble_protocol",
                        _fake_assemble)

    _build_protocol(jid)

    assert calls == []
    with get_session() as s:
        assert s.get(Job, jid).status == "cancelled"
        assert s.scalars(select(Protocol).where(
            Protocol.job_id == jid)).first() is None
    assert _protocol_files(env / "archive") == []
    assert "llm_cancelled" in _events(jid)


def test_cancel_during_llm_does_not_write_protocol(env, monkeypatch):
    """Отмена, пришедшая во время LLM-запроса, отменяет запись после него."""
    from mnema.core.db import get_session
    from mnema.core.jobs_api import cancel_job
    from mnema.core.models import Job, Protocol
    from mnema.worker.tasks import _build_protocol

    jid = _mkjob()

    def cancel_and_reply(*a, **k):
        cancel_job(jid)  # оператор нажал «Отменить», пока ждали LLM
        return {"summary": "протокол отменённой встречи"}

    calls = _patch_llm(monkeypatch, cancel_and_reply)
    assemble_calls = []
    monkeypatch.setattr("mnema.core.protocol_md.assemble_protocol",
                        lambda *a, **k: assemble_calls.append(a))

    _build_protocol(jid)

    assert len(calls) == 1  # LLM-вызов уже начался и завершился
    assert assemble_calls == []  # но файлы после отмены не пишутся
    with get_session() as s:
        assert s.get(Job, jid).status == "cancelled"
        assert s.scalars(select(Protocol).where(
            Protocol.job_id == jid)).first() is None
    assert _protocol_files(env / "archive") == []
    assert "llm_cancelled" in _events(jid)


def test_deleted_job_skips_llm_without_raising(env, monkeypatch):
    """Job удалён во время обработки: worker тихо завершается без LLM."""
    from sqlalchemy import delete

    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    from mnema.worker.tasks import _build_protocol

    jid = _mkjob()
    with get_session() as s:
        s.execute(delete(Segment).where(Segment.job_id == jid))
        s.execute(delete(Job).where(Job.id == jid))
        s.commit()
    calls = _patch_llm(monkeypatch, lambda *a, **k: {"summary": "x"})

    _build_protocol(jid)  # не должно быть LookupError/NoneType

    assert calls == []
    assert _protocol_files(env / "archive") == []


def test_processing_job_still_builds_protocol(env, monkeypatch):
    """Обычный поток не сломан: processing -> LLM -> файлы -> Protocol -> done."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Protocol
    from mnema.worker.tasks import _build_protocol

    jid = _mkjob()
    calls = _patch_llm(monkeypatch, lambda *a, **k: {"summary": "итог"})
    monkeypatch.setattr("mnema.core.protocol_md.assemble_protocol",
                        _fake_assemble)

    _build_protocol(jid)

    assert len(calls) == 1
    with get_session() as s:
        assert s.get(Job, jid).status == "done"
        proto = s.scalars(select(Protocol).where(
            Protocol.job_id == jid)).first()
        assert proto is not None
        assert proto.json_data["summary"] == "итог"
        assert proto.md_path and proto.docx_path
    assert len(_protocol_files(env / "archive")) == 2
    events = _events(jid)
    assert "llm_start" in events and "llm_done" in events
    assert "llm_cancelled" not in events
