"""Пути протоколов в архиве: одинаковые темы не должны пересекаться."""
import datetime as dt

from mnema.core.models import Job


def test_protocol_dirs_are_unique_for_same_topic(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path))
    from mnema.worker.tasks import _protocol_out_dir

    when = dt.datetime(2026, 1, 15, 10, 0, tzinfo=dt.timezone.utc)
    first = Job(id=1, topic="Планёрка", start_at=when)
    second = Job(id=2, topic="Планёрка", start_at=when)

    first_dir = _protocol_out_dir(first)
    second_dir = _protocol_out_dir(second)

    assert first_dir != second_dir
    assert first_dir.name.endswith("-job1")
    assert second_dir.name.endswith("-job2")
    assert first_dir.parent == second_dir.parent


def test_protocol_dir_has_safe_fallback_for_empty_topic(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path))
    from mnema.worker.tasks import _protocol_out_dir

    job = Job(id=7, topic="", start_at=dt.datetime(2026, 1, 15,
                                                 tzinfo=dt.timezone.utc))
    assert _protocol_out_dir(job).name == "meeting-job7"
