"""Подтверждение завершения записи по письму (confirm-end): API + письмо.

Redis недоступен в тестах (noop) — проверяем создание запроса, одноразовость
токена, письмо с двумя ссылками и внутренний stop-путь.
"""
import io
import logging
import os

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _recording_job(client) -> int:
    jid = client.post("/api/jobs", json={
        "meeting_id": "999000111", "topic": "Встреча под вопросом"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    return jid


def test_confirm_end_creates_request_and_event(client):
    jid = _recording_job(client)
    r = client.post(f"/api/jobs/{jid}/confirm-end",
                    json={"reason": "нет измерений уровня после окончания"})
    assert r.status_code == 200 and r.json()["ok"] is True
    ev = client.get(f"/api/jobs/{jid}").json()["events"]
    assert any(e["event"] == "confirm_end_requested" for e in ev)


def test_confirm_end_dedup_pending(client):
    jid = _recording_job(client)
    r1 = client.post(f"/api/jobs/{jid}/confirm-end", json={})
    r2 = client.post(f"/api/jobs/{jid}/confirm-end", json={})
    assert r1.json()["request_id"] == r2.json()["request_id"]
    assert r2.json().get("already_pending") is True


def test_confirm_end_rejected_when_not_recording(client):
    jid = client.post("/api/jobs", json={"meeting_id": "999000112"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/confirm-end", json={})
    assert r.status_code == 409


def test_confirm_end_unknown_job_404(client):
    r = client.post("/api/jobs/999999/confirm-end", json={})
    assert r.status_code == 404


def test_confirm_link_confirms_once(client, monkeypatch):
    stops: list[tuple[int, str | None]] = []
    monkeypatch.setattr("mnema.core.jobs_launch.request_stop",
                        lambda jid, reason=None: stops.append((jid, reason)) or True)
    jid = _recording_job(client)
    rid = client.post(f"/api/jobs/{jid}/confirm-end", json={"reason": "r"}).json()["request_id"]

    from mnema.core.db import get_session
    from mnema.core.models import ConfirmEndRequest
    with get_session() as s:
        token = s.get(ConfirmEndRequest, rid).token

    r = client.get(f"/confirm-end/{token}")
    assert r.status_code == 200 and "Завершить запись" in r.text
    assert stops == []  # GET не меняет состояние (prefetch почты)

    r1 = client.post(f"/confirm-end/{token}")
    assert r1.status_code == 200 and "подтверждено" in r1.text.lower()
    assert stops == [(jid, "manual_leave")]
    with get_session() as s:
        assert s.get(ConfirmEndRequest, rid).status == "confirmed"

    r2 = client.post(f"/confirm-end/{token}")  # повторная ссылка — не повторяет stop
    assert r2.status_code == 200 and "уже обработан" in r2.text.lower()
    assert stops == [(jid, "manual_leave")]


def test_confirm_link_unknown_token_404(client):
    assert client.get("/confirm-end/net-takogo-tokena").status_code == 404
    assert client.post("/confirm-end/net-takogo-tokena").status_code == 404


def test_confirm_link_expires(client, monkeypatch):
    stops: list[tuple[int, str | None]] = []
    monkeypatch.setattr("mnema.core.jobs_launch.request_stop",
                        lambda jid, reason=None: stops.append((jid, reason)) or True)
    monkeypatch.setenv("CONFIRM_END_TTL_HOURS", "1")
    jid = _recording_job(client)
    rid = client.post(f"/api/jobs/{jid}/confirm-end", json={"reason": "r"}).json()["request_id"]

    import datetime as _dt
    from mnema.core.db import get_session
    from mnema.core.models import ConfirmEndRequest
    with get_session() as s:
        req = s.get(ConfirmEndRequest, rid)
        token = req.token
        req.created_ts = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=2)
        s.commit()

    r = client.post(f"/confirm-end/{token}")
    assert r.status_code == 200 and "истёк" in r.text.lower()
    assert stops == []
    with get_session() as s:
        assert s.get(ConfirmEndRequest, rid).status == "expired"


def test_expire_confirm_end_maintenance(client, monkeypatch):
    monkeypatch.setenv("CONFIRM_END_TTL_HOURS", "1")
    jid = _recording_job(client)
    rid = client.post(f"/api/jobs/{jid}/confirm-end", json={}).json()["request_id"]
    import datetime as _dt
    from mnema.core.db import get_session
    from mnema.core.models import ConfirmEndRequest
    with get_session() as s:
        req = s.get(ConfirmEndRequest, rid)
        req.created_ts = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=2)
        s.commit()
    from mnema.core.pipeline import expire_confirm_end_requests
    assert expire_confirm_end_requests() == 1
    with get_session() as s:
        assert s.get(ConfirmEndRequest, rid).status == "expired"


def test_confirm_end_notification_has_both_links_and_screenshot(
        client, tmp_path, monkeypatch):
    from pathlib import Path
    root = tmp_path / "failure_screenshots"
    root.mkdir(parents=True, exist_ok=True)
    shot = root / "job_shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    jid = _recording_job(client)
    r = client.post(f"/api/jobs/{jid}/confirm-end",
                    json={"reason": "slepoy detektor",
                          "screenshot_path": str(shot)})
    assert r.status_code == 200

    from mnema.core.db import get_session
    from mnema.core.models import Notification
    with get_session() as s:
        n = [x for x in s.query(Notification).all() if x.kind == "confirm_end"]
    assert len(n) == 1
    assert "confirm-end/" in n[0].body
    assert n[0].screenshot_path == str(shot)

    from mnema.core.notify import NotifyService
    msg = NotifyService(sender=lambda m: None).build_message(n[0])
    html = "\n".join(p.get_payload(decode=True).decode("utf-8", "ignore")
                     for p in msg.walk()
                     if p.get_content_type() == "text/html")
    assert "/confirm-end/" in html           # ссылка «Завершить»
    assert "cid:failure_screenshot" in html  # скриншот inline в письме


# --- P2-5: токен confirm-end не попадает в access-log uvicorn ---------------

def _access_record(path: str) -> logging.LogRecord:
    """Запись в том виде, в каком её создаёт uvicorn.access."""
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5555", "GET", path, "1.1", 200), None)


def _render_access(record) -> str:
    from uvicorn.logging import AccessFormatter
    handler = logging.StreamHandler(stream=io.StringIO())
    handler.setFormatter(AccessFormatter(
        fmt='%(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False))
    logger = logging.getLogger("uvicorn.access")
    logger.addHandler(handler)
    try:
        logger.handle(record)
        return handler.stream.getvalue()
    finally:
        logger.removeHandler(handler)


def test_access_log_masks_confirm_end_token():
    from mnema.core.log_setup import install_access_log_redaction
    install_access_log_redaction()
    token = "SECRET-token_ABC123"
    out = _render_access(_access_record(f"/confirm-end/{token}?src=mail"))
    assert token not in out
    assert "/confirm-end/***?src=mail" in out


def test_access_log_keeps_other_paths():
    from mnema.core.log_setup import install_access_log_redaction
    install_access_log_redaction()
    rec = _access_record("/api/jobs/42")
    out = _render_access(rec)
    assert "/api/jobs/42" in out
    assert "***" not in out


def test_install_access_log_redaction_is_idempotent():
    from mnema.core.log_setup import (ConfirmEndTokenMaskFilter,
                                      install_access_log_redaction)
    install_access_log_redaction()
    install_access_log_redaction()
    filters = [f for f in logging.getLogger("uvicorn.access").filters
               if isinstance(f, ConfirmEndTokenMaskFilter)]
    assert len(filters) == 1


def test_mask_confirm_end_tokens_text():
    from mnema.core.log_setup import mask_confirm_end_tokens
    assert mask_confirm_end_tokens(
        "Завершить: https://mnema.local/confirm-end/abc_DEF-1 в письме"
    ) == "Завершить: https://mnema.local/confirm-end/*** в письме"
    # токена нет — строка не меняется (в т.ч. API-маршрут без токена)
    assert mask_confirm_end_tokens("/api/jobs/7/confirm-end") \
        == "/api/jobs/7/confirm-end"

