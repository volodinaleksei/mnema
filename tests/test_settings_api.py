"""API и web-UI настроек: маска секретов, валидация, сброс, аудит, CSRF."""
import os
import re

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-settings.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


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
    monkeypatch.delenv("API_TOKEN", raising=False)
    from mnema.core import settings
    settings.clear_cache()
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c
    settings.clear_cache()


def _csrf(client):
    page = client.get("/settings")
    assert page.status_code == 200
    m = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert m, page.text[:500]
    return m.group(1)


def _find(items, name):
    return next(i for i in items if i["name"] == name)


def test_settings_api_masks_secret(client):
    r = client.get("/api/settings")
    assert r.status_code == 200
    data = r.json()
    assert data["count"] > 0
    secret = _find([i for g in data["groups"] for i in g["keys"]], "SMTP_PASSWORD")
    assert secret["value"] is None
    assert secret["secret"] is True


def test_settings_api_patch_and_reset(client):
    r = client.patch("/api/settings", json={"values": {"MAIL_POLL_MIN": "11"}})
    assert r.status_code == 200, r.text
    assert "MAIL_POLL_MIN" in r.json()["updated"]

    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "MAIL_POLL_MIN")
    assert (item["value"], item["source"]) == ("11", "ui")

    r = client.delete("/api/settings/MAIL_POLL_MIN")
    assert r.status_code == 200
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "MAIL_POLL_MIN")
    assert item["source"] != "ui"


def test_settings_api_validation_is_atomic(client):
    r = client.patch("/api/settings", json={"values": {
        "MAIL_POLL_MIN": "12", "SMTP_PORT": "bad"}})
    assert r.status_code == 422
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "MAIL_POLL_MIN")
    assert item["source"] != "ui"


def test_settings_api_secret_write_only(client):
    r = client.patch("/api/settings", json={"secrets": {"SMTP_PASSWORD": "p@ss"}})
    assert r.status_code == 200, r.text
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "SMTP_PASSWORD")
    assert item["has_value"] is True and item["value"] is None
    assert "p@ss" not in client.get("/api/settings").text

    r = client.delete("/api/settings/SMTP_PASSWORD")
    assert r.status_code == 200
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "SMTP_PASSWORD")
    assert item["has_value"] is False


def test_sample_max_bytes_uses_ui_setting(client):
    from mnema.api.main import sample_max_bytes
    assert client.patch("/api/settings", json={
        "values": {"SAMPLE_MAX_MB": "32"}}).status_code == 200
    assert sample_max_bytes() == 32 * 1024 * 1024


def test_settings_api_audit(client):
    client.patch("/api/settings", json={"values": {"MAIL_POLL_MIN": "13"}})
    rows = client.get("/api/settings/audit").json()
    assert any(r["key"] == "MAIL_POLL_MIN" and r["new_value"] == "13"
               for r in rows)


def test_settings_web_save_and_csrf(client):
    token = _csrf(client)
    r = client.post("/settings", data={"csrf": token, "MAIL_POLL_MIN": "14"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/settings?ok=1").status_code == 200
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "MAIL_POLL_MIN")
    assert item["value"] == "14"


def test_settings_web_rejects_missing_csrf(client):
    r = client.post("/settings", data={"MAIL_POLL_MIN": "15"})
    assert r.status_code == 400


def test_settings_web_invalid_value_keeps_form(client):
    token = _csrf(client)
    r = client.post("/settings", data={"csrf": token, "MAIL_POLL_MIN": "0"})
    assert r.status_code == 400
    assert "MAIL_POLL_MIN" in r.text
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "MAIL_POLL_MIN")
    assert item["source"] != "ui"


def test_settings_web_reset(client):
    token = _csrf(client)
    client.post("/settings", data={"csrf": token, "MAIL_POLL_MIN": "16"})
    token = _csrf(client)
    r = client.post("/settings/reset",
                    data={"csrf": token, "key": "MAIL_POLL_MIN"},
                    follow_redirects=False)
    assert r.status_code == 303
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "MAIL_POLL_MIN")
    assert item["source"] != "ui"


def test_settings_cron_is_rescheduled(client):
    r = client.patch("/api/settings", json={"values": {
        "SESSION_HEALTHCRON": "15 3 * * *"}})
    assert r.status_code == 200, r.text
    from mnema.core.scheduler import get_scheduler
    job = get_scheduler().get_job("session_health")
    assert job is not None
    trigger = str(job.trigger)
    assert "hour='3'" in trigger and "minute='15'" in trigger


def test_settings_page_marks_nav_and_has_no_secret_value(client):
    client.patch("/api/settings", json={"secrets": {"SMTP_PASSWORD": "topsecret"}})
    html = client.get("/settings").text
    assert 'href="/settings" class="active" aria-current="page"' in html
    assert "История изменений" in html
    assert "topsecret" not in html


def test_settings_api_requires_token_when_configured(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "secret-token")
    assert client.get("/api/settings").status_code == 401
    r = client.get("/api/settings", headers={"X-API-Key": "secret-token"})
    assert r.status_code == 200


def test_settings_actor_falls_back_operator_never_token(monkeypatch):
    """actor — имя вошедшего (или «operator»), а не IP; секрет никогда не
    попадает в значение (аудит 12.2026: раньше был «IP/operator»)."""
    from starlette.requests import Request
    from mnema.api.common import settings_actor
    monkeypatch.setenv("API_TOKEN", "super-secret")
    req = Request({"type": "http", "client": ("1.2.3.4", 1),
                   "headers": [], "method": "GET", "path": "/"})
    actor = settings_actor(req)
    assert actor == "operator"
    assert "super-secret" not in actor


def test_settings_default_submit_is_save_not_reset(client):
    # Enter в поле нажимает первую submit-кнопку формы. Кнопки «↺»
    # (formaction=/settings/reset) появляются раньше видимой «Сохранить»,
    # поэтому default button должна быть невидимая save-кнопка в начале формы:
    # иначе ввод сбрасывал ключ вместо сохранения.
    client.patch("/api/settings", json={"values": {"MAIL_POLL_MIN": "21"}})
    html = client.get("/settings").text
    default_at = html.find('<button type="submit" class="form-default-submit"')
    reset_at = html.find('formaction="/settings/reset"')
    save_at = html.find(">Сохранить<")
    assert default_at != -1, "нет default submit перед кнопками сброса"
    assert reset_at != -1 and save_at != -1
    assert default_at < reset_at < save_at


def test_settings_bool_toggles_autosave(client):
    # Переключатели сохраняются сразу при смене (data-autosave), без прокрутки
    # к кнопке «Сохранить»; enum и текстовые поля ждут обычного Save.
    html = client.get("/settings").text
    assert '<select name="MAIL_SCAN" data-autosave="1">' in html
    assert '<select name="MAIL_IMAP_SECURITY" data-autosave="1">' not in html
    assert "data-autosave" in html and "requestSubmit" in html


def test_settings_rejects_invalid_mail_filter_regexp(client):
    for key in ("MAIL_TOPIC_MATCHES", "MAIL_TOPIC_NOT_MATCHES",
                "MAIL_ROOM_MATCHES", "MAIL_ROOM_NOT_MATCHES"):
        r = client.patch("/api/settings", json={"values": {key: "[unclosed"}})
        assert r.status_code == 422, (key, r.text)
        assert r.json()["detail"][0]["key"] == key
    assert "MAIL_TOPIC_MATCHES" not in client.patch(
        "/api/settings", json={"values": {"MAIL_POLL_MIN": "17"}}).json()["updated"]


def test_settings_accepts_valid_mail_filter_regexp(client):
    r = client.patch("/api/settings", json={"values": {
        "MAIL_TOPIC_MATCHES": "  Планёрка.*  "}})
    assert r.status_code == 200, r.text
    item = _find([i for g in client.get("/api/settings").json()["groups"]
                  for i in g["keys"]], "MAIL_TOPIC_MATCHES")
    assert item["value"] == "Планёрка.*"
