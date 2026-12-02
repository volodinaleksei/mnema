"""Ошибка alembic при старте api не должна оставлять сервис на старой схеме."""
import subprocess

import pytest


def test_alembic_failure_stops_startup(monkeypatch):
    monkeypatch.setenv("ALEMBIC_UPGRADE_ON_START", "1")

    class Result:
        returncode = 1
        stdout = ""
        stderr = "no such column: jobs.end_at"

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: Result())
    from mnema.api.main import _alembic_upgrade_head
    with pytest.raises(RuntimeError, match="alembic"):
        _alembic_upgrade_head()
