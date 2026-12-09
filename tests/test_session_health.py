"""Приём результата health-check Zoom-сессии из redis в SessionHealth (FT-24).

web-bot кладёт {ok, ts} в `mnema:session_health`, api переносит это в БД.
Без redis приём — no-op, но не ошибка.
"""
import json
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-session.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


class FakeRedis:
    def __init__(self, raw_items):
        self.items = list(raw_items)

    def rpop(self, key):
        return self.items.pop(0) if self.items else None


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401 — регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    yield engine


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def test_record_result_saves_latest(db):
    from mnema.core.session_health import latest, record_result
    record_result(True, "2026-01-01T10:00:00Z", "ok")
    h = latest()
    assert h.ok is True
    assert h.detail == "ok"


def test_parse_ts_accepts_z_and_naive():
    from mnema.core.session_health import _parse_ts
    assert _parse_ts("2026-01-01T10:00:00Z").tzinfo is not None
    assert _parse_ts("2026-01-01T10:00:00").tzinfo is not None


def test_drain_results_persists_and_empties_queue(db, monkeypatch):
    fake = FakeRedis([
        json.dumps({"ok": True, "ts": "2026-01-01T10:00:00Z"}),
        json.dumps({"ok": False, "ts": "2026-01-01T11:00:00Z",
                    "detail": "login_required"}),
    ])
    monkeypatch.setattr("redis.Redis.from_url", lambda *a, **k: fake)
    from mnema.core.session_health import drain_results, latest
    assert drain_results() == 2
    assert fake.items == []
    h = latest()  # самая свежая проверка
    assert h.ok is False
    assert h.detail == "login_required"


def test_drain_results_without_redis_is_noop(db):
    from mnema.core.session_health import drain_results
    assert drain_results() == 0


def test_drain_results_skips_bad_payload(db, monkeypatch):
    fake = FakeRedis(["not-json", json.dumps({"ok": True,
                                              "ts": "2026-01-01T10:00:00Z"})])
    monkeypatch.setattr("redis.Redis.from_url", lambda *a, **k: fake)
    from mnema.core.session_health import drain_results
    assert drain_results() == 1


def test_api_session_check_reports_queued(client, monkeypatch):
    from mnema.core import jobs_launch
    monkeypatch.setattr(jobs_launch, "request_session_healthcheck",
                        lambda: True)
    r = client.post("/api/session/check")
    assert r.status_code == 200
    assert r.json()["queued"] is True


def test_api_session_check_reports_unavailable(client, monkeypatch):
    from mnema.core import jobs_launch
    monkeypatch.setattr(jobs_launch, "request_session_healthcheck",
                        lambda: False)
    r = client.post("/api/session/check")
    assert r.json()["queued"] is False


def test_api_session_health_returns_latest(client):
    from mnema.core.session_health import record_result
    record_result(True, "2026-01-01T10:00:00Z", "ok")
    r = client.get("/api/session/health")
    body = r.json()
    assert body["ok"] is True
    assert body["detail"] == "ok"
    assert body["checked_ts"]


def test_api_session_health_empty(client):
    r = client.get("/api/session/health")
    assert r.json() == {"ok": None, "detail": None, "checked_ts": None}
