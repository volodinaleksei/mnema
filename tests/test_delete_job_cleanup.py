"""P1-3: удаление job чистит data/jobs/<id>, SQLite не переиспользует id.

Раньше delete_job удалял только пути из БД: каталог с meeting-full.wav/mp3 и
остатками raw-чанков оставался. А Job.id без AUTOINCREMENT в SQLite отдавал
освободившийся id новой встрече — она могла подхватить чужое аудио.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("DATA_DIR", "/tmp/test-delete-cleanup")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-delete-cleanup-archive")
os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401 — регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    yield tmp_path
    set_engine_for_test(None)


def _mk_job(status: str = "scheduled") -> int:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = Job(topic="Удаляемая", status=status,
                  start_at=dt.datetime.now(dt.timezone.utc))
        s.add(job)
        s.commit()
        return job.id


def test_delete_job_removes_job_directory(env):
    from mnema.core.jobs_api import delete_job
    from mnema.core.paths import job_dir

    jid = _mk_job()
    d = job_dir(jid)
    d.mkdir(parents=True)
    (d / "meeting-full.wav").write_bytes(b"RIFF-full")
    (d / "meeting-full.mp3").write_bytes(b"ID3-full")
    raw = d / "raw-chunks"
    raw.mkdir()
    (raw / "000.part").write_bytes(b"chunk")
    # чужой каталог соседней встречи не должен пострадать
    other = job_dir(jid + 1)
    other.mkdir(parents=True)
    (other / "meeting.wav").write_bytes(b"keep")

    assert delete_job(jid) is True

    assert not d.exists()
    assert other.exists() and (other / "meeting.wav").exists()


def test_delete_job_returns_false_for_unknown_id(env):
    from mnema.core.jobs_api import delete_job
    assert delete_job(999999) is False


def test_sqlite_job_id_not_reused_after_delete(env):
    from mnema.core.jobs_api import delete_job

    first = _mk_job()
    assert delete_job(first) is True
    second = _mk_job()
    assert second > first


@pytest.mark.parametrize("status", ["processing", "uploading"])
def test_delete_busy_job_rejected(env, status):
    from mnema.core.db import get_session
    from mnema.core.jobs_api import JobBusy, delete_job
    from mnema.core.models import Job
    from mnema.core.paths import job_dir

    jid = _mk_job(status=status)
    d = job_dir(jid)
    d.mkdir(parents=True)
    (d / "meeting.wav").write_bytes(b"RIFF")

    with pytest.raises(JobBusy):
        delete_job(jid)

    with get_session() as s:
        assert s.get(Job, jid) is not None
    assert d.exists()


def test_delete_terminal_job_still_allowed(env):
    from mnema.core.db import get_session
    from mnema.core.jobs_api import delete_job
    from mnema.core.models import Job

    jid = _mk_job(status="done")
    assert delete_job(jid) is True
    with get_session() as s:
        assert s.get(Job, jid) is None
