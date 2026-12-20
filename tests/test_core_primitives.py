"""Общие примитивы core: paths / fmt / events (аудит 12.2026).

До правки вычисление DATA_DIR/jobs/<id>, _fmt(sec) и _event дублировались
в 3-8 местах с разной нормализацией; теперь единые модули, а core больше
не импортирует приватные хелперы из worker (кроме _run_speaker).
"""
import datetime as dt
import os
from pathlib import Path

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-paths.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

from mnema.core import fmt, paths  # noqa: E402


# ------------------------------------------------------------------ paths
def test_data_dir_default_and_env(monkeypatch, tmp_path):
    monkeypatch.delenv("DATA_DIR", raising=False)
    assert paths.data_dir() == Path("/data")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert paths.data_dir() == tmp_path


def test_job_paths_standard_names(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    p = paths.job_paths(42)
    assert p["dir"] == tmp_path / "jobs" / "42"
    assert p["wav"] == tmp_path / "jobs" / "42" / "meeting.wav"
    assert p["mp3"] == tmp_path / "jobs" / "42" / "meeting.mp3"
    assert p["steno"] == tmp_path / "jobs" / "42" / "steno.md"
    assert p["webm"] == tmp_path / "jobs" / "42" / "raw.webm"
    assert p["full_wav"] == tmp_path / "jobs" / "42" / "meeting-full.wav"
    assert (tmp_path / "jobs" / "42").is_dir()  # ensure=True по умолчанию


def test_job_paths_without_ensure(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    p = paths.job_paths(7, ensure=False)
    assert not (tmp_path / "jobs" / "7").exists()
    assert p["wav"] == tmp_path / "jobs" / "7" / "meeting.wav"


def test_derived_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert paths.uploads_dir() == tmp_path / "uploads"
    assert paths.screenshots_dir() == tmp_path / "failure_screenshots"
    assert paths.voice_samples_dir(3) == tmp_path / "voice_samples" / "3"
    assert paths.mail_state_path() == tmp_path / "mail_state.json"
    assert paths.jobs_root() == tmp_path / "jobs"


def test_archive_dir_default_and_env(monkeypatch, tmp_path):
    monkeypatch.delenv("ARCHIVE_DIR", raising=False)
    assert paths.archive_dir() == Path("/data/archive")
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "arch"))
    assert paths.archive_dir() == tmp_path / "arch"


# -------------------------------------------------------------------- fmt
@pytest.mark.parametrize(("sec", "expected"), [
    (0, "00:00:00"), (59, "00:00:59"), (60, "00:01:00"),
    (3661, "01:01:01"), (86399, "23:59:59"), (90000, "25:00:00"),
])
def test_fmt_ts_positive(sec, expected):
    assert fmt.fmt_ts(sec) == expected


@pytest.mark.parametrize("sec", [None, -5, -0.9])
def test_fmt_ts_clamps_invalid(sec):
    assert fmt.fmt_ts(sec) == "00:00:00"


def test_fmt_ts_floats_truncated():
    assert fmt.fmt_ts(59.9) == "00:00:59"


# ----------------------------------------------------------------- events
@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    yield
    set_engine_for_test(None)


def _mk_job() -> int:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic="T", status="processing",
                start_at=dt.datetime.now(dt.timezone.utc))
        s.add(j)
        s.commit()
        return j.id


def test_log_event_writes_and_truncates(db):
    from mnema.core.db import get_session
    from mnema.core.events import log_event
    from mnema.core.models import SessionEvent
    from sqlalchemy import select
    jid = _mk_job()
    log_event(jid, "test_event", "x" * 2000)
    with get_session() as s:
        ev = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid)).first()
        assert ev.event == "test_event"
        assert len(ev.detail) == 1000  # обрезка до 1000 (бывшие [:500] разъезжались)


def test_core_does_not_import_worker_privates():
    # слойка: core не тянет приватные хелперы из worker (в т.ч. _run_speaker
    # после переноса voiceprint-матчинга в core/speaker_match.py)
    import subprocess
    import sys
    code = (
        "import pathlib, sys\n"
        "root = pathlib.Path('mnema/core')\n"
        "bad = []\n"
        "for f in root.glob('*.py'):\n"
        "    for i, line in enumerate(f.read_text().splitlines(), 1):\n"
        "        if 'worker.tasks import' in line and not line.strip().startswith('#'):\n"
        "            bad.append(f'{f}:{i}: {line.strip()}')\n"
        "print('\\n'.join(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout
