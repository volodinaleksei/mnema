"""Ретраи выгрузки: сброс attempts/forgotten и метка «забытых» job'ов.

In-memory SQLite; EXPORT_DIR/DATA_DIR — через monkeypatch на tmp_path.
Реальной сети нет (транспорт — хостовый CIFS-маунт, не предмет этих тестов).
"""
import datetime as dt
import os

import pytest
from sqlalchemy import create_engine, select, StaticPool

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ.setdefault("APP_TZ", "Europe/Moscow")

DAY_UTC = dt.datetime(2026, 9, 30, 20, 30, tzinfo=dt.timezone.utc)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401  регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("EXPORT_DIR", raising=False)
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    return tmp_path


def _mkjob(topic="Planerka", status="done", export_json=None,
           created_ts=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic=topic, status=status, ended_ts=DAY_UTC,
                export_json=export_json, created_ts=created_ts)
        s.add(j)
        s.commit()
        return j.id


def _mk_audio(job_id: int, kind: str = "mp3", content: bytes = b"ID3audio"):
    from mnema.worker.tasks import _job_paths
    p = _job_paths(job_id)[kind]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    return p


def _mk_protocol(job_id: int, tmp_path):
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    md = tmp_path / "archive" / f"protocol-{job_id}.md"
    docx = tmp_path / "archive" / f"protocol-{job_id}.docx"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text("# Prot\n", encoding="utf-8")
    docx.write_bytes(b"PK fake docx")
    with get_session() as s:
        s.add(Protocol(job_id=job_id, md_path=str(md), docx_path=str(docx),
                       json_data={}))
        s.commit()
    return md, docx


def _job_export(job_id: int):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        return s.get(Job, job_id).export_json


def _events(job_id: int):
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        return list(s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == job_id)).all())


def _share(monkeypatch, tmp_path):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "share"))
    (tmp_path / "share").mkdir()


# ---------------------------------------------------------------- attempts reset
def test_partial_audio_export_keeps_attempts(env, monkeypatch, tmp_path):
    """Аудио выгружено, протокол ещё нет — attempts не обнуляется."""
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    jid = _mkjob(export_json={"attempts": 2})
    _mk_audio(jid)
    _mk_protocol(jid, tmp_path)
    assert export.export_recording(jid) is True
    ej = _job_export(jid)
    assert ej["attempts"] == 2
    assert not ej.get("protocol_md")


def test_protocol_export_completes_and_resets_attempts(env, monkeypatch,
                                                       tmp_path):
    """После протокола выгружать нечего — attempts сброшен, forgotten снят."""
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    jid = _mkjob(export_json={"attempts": 2, "forgotten": True})
    _mk_audio(jid)
    _mk_protocol(jid, tmp_path)
    assert export.export_recording(jid) is True
    assert _job_export(jid)["attempts"] == 2
    assert export.export_protocol_files(jid) is True
    ej = _job_export(jid)
    assert ej["attempts"] == 0
    assert "forgotten" not in ej


def test_retry_exports_both_and_resets_attempts(env, monkeypatch, tmp_path):
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    jid = _mkjob(status="done", export_json={"attempts": 3})
    _mk_audio(jid)
    _mk_protocol(jid, tmp_path)
    assert export.retry_pending_exports() == 1
    ej = _job_export(jid)
    assert ej["attempts"] == 0
    assert ej.get("audio") and ej.get("protocol_md") and ej.get("protocol_docx")


def test_idempotent_audio_export_resets_stale_attempts(env, monkeypatch,
                                                       tmp_path):
    """Аудио уже на шаре и протоколы тоже: повторный вызов чистит маркеры."""
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    jid = _mkjob()
    _mk_audio(jid)
    _mk_protocol(jid, tmp_path)
    assert export.export_recording(jid) is True
    assert export.export_protocol_files(jid) is True
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = s.get(Job, jid)
        ej = dict(job.export_json or {})
        ej["attempts"] = 4
        job.export_json = ej
        s.commit()
    assert export.export_recording(jid) is True  # идемпотентная ветка
    assert _job_export(jid)["attempts"] == 0


# ------------------------------------------------------------ forgotten marker
def test_old_incomplete_job_marked_forgotten(env, monkeypatch, tmp_path):
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    monkeypatch.setenv("EXPORT_RETRY_DAYS", "1")
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    jid = _mkjob(status="done", created_ts=old)
    _mk_audio(jid)
    assert export.retry_pending_exports() == 0  # вне окна — не выгружаем
    ej = _job_export(jid)
    assert ej["forgotten"] is True
    assert any(e.event == "export_forgotten" for e in _events(jid))


def test_old_complete_job_not_marked_forgotten(env, monkeypatch, tmp_path):
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    monkeypatch.setenv("EXPORT_RETRY_DAYS", "1")
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    jid = _mkjob(status="done", created_ts=old,
                 export_json={"audio": str(tmp_path / "share" / "x.mp3")})
    assert export.retry_pending_exports() == 0
    assert not (_job_export(jid) or {}).get("forgotten")
    assert not any(e.event == "export_forgotten" for e in _events(jid))


def test_forgotten_marking_is_bounded_and_idempotent(env, monkeypatch,
                                                     tmp_path):
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    monkeypatch.setenv("EXPORT_RETRY_DAYS", "1")
    now = dt.datetime.now(dt.timezone.utc)
    ids = []
    for i in range(8):
        jid = _mkjob(status="done",
                     created_ts=now - dt.timedelta(days=3, minutes=7 - i))
        _mk_audio(jid)
        ids.append(jid)
    assert export.retry_pending_exports(limit=3) == 0
    marked = [j for j in ids if (_job_export(j) or {}).get("forgotten")]
    assert sorted(marked) == sorted(ids[-3:])  # limit + самые свежие у cutoff
    # повторный тик не помечает заново и не уходит вглубь архива
    assert export.retry_pending_exports(limit=3) == 0
    assert len([j for j in ids
                if (_job_export(j) or {}).get("forgotten")]) == 3
    events = [e for j in ids for e in _events(j)
              if e.event == "export_forgotten"]
    assert len(events) == 3


def test_manual_export_clears_forgotten(env, monkeypatch, tmp_path):
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    monkeypatch.setenv("EXPORT_RETRY_DAYS", "1")
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    jid = _mkjob(status="done", created_ts=old, export_json={"attempts": 5})
    _mk_audio(jid)
    assert export.retry_pending_exports() == 0
    assert _job_export(jid)["forgotten"] is True
    assert export.export_recording(jid) is True  # ручная выгрузка
    ej = _job_export(jid)
    assert "forgotten" not in ej
    assert ej["attempts"] == 0


def test_window_disabled_never_marks_forgotten(env, monkeypatch, tmp_path):
    from mnema.core import export
    _share(monkeypatch, tmp_path)
    monkeypatch.setenv("EXPORT_RETRY_DAYS", "0")
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=500)
    jid = _mkjob(status="done", created_ts=old)
    _mk_audio(jid)
    assert export.retry_pending_exports() == 1  # окно выключено — ретраим
    assert not (_job_export(jid) or {}).get("forgotten")
