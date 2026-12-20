"""P3-3: HSTS и Secure-cookie за TLS reverse-proxy.

HSTS выставляется только на реальном HTTPS. Схема за прокси берётся из
X-Forwarded-Proto только при TRUST_PROXY_HEADERS=1: без доверия заголовок
игнорируется, иначе клиент подделал бы `https` поверх plaintext.
"""
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-sec")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-sec.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

HSTS = "max-age=15552000; includeSubDomains"


@pytest.fixture()
def web(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _https_client():
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    return TestClient(app, base_url="https://testserver")


def test_no_hsts_on_plain_http(web):
    r = web.get("/health")
    assert r.status_code in (200, 503)
    assert "strict-transport-security" not in r.headers


def test_hsts_on_direct_https():
    with _https_client() as c:
        r = c.get("/health")
        assert r.headers["strict-transport-security"] == HSTS


def test_hsts_from_forwarded_proto_when_trusted(web, monkeypatch):
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    r = web.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert r.headers["strict-transport-security"] == HSTS


def test_forwarded_proto_ignored_without_trust(web, monkeypatch):
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    r = web.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert "strict-transport-security" not in r.headers


def test_forwarded_http_disables_hsts_even_on_https(monkeypatch):
    # Внешняя схема — http (прокси терминирует TLS выше), HSTS не ставим.
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    with _https_client() as c:
        r = c.get("/health", headers={"X-Forwarded-Proto": "http"})
        assert "strict-transport-security" not in r.headers


def test_csrf_cookie_secure_behind_trusted_proxy(web, monkeypatch):
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    r = web.get("/", headers={"X-Forwarded-Proto": "https"})
    assert "mnema_csrf=" in r.headers.get("set-cookie", "")
    assert "secure" in r.headers.get("set-cookie", "").lower()


def test_csrf_cookie_not_secure_without_trust(web, monkeypatch):
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    r = web.get("/", headers={"X-Forwarded-Proto": "https"})
    assert "mnema_csrf=" in r.headers.get("set-cookie", "")
    assert "secure" not in r.headers.get("set-cookie", "").lower()


def test_auth_cookie_secure_behind_trusted_proxy(web, monkeypatch):
    from mnema.core import auth_service
    monkeypatch.setenv("API_TOKEN", "sekrit")
    auth_service.create_user("boss", "correct-horse-battery-sh", "admin")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    r = web.post("/auth/login",
                 data={"username": "boss", "password": "correct-horse-battery-sh"},
                 headers={"X-Forwarded-Proto": "https",
                          "Origin": "https://testserver"},
                 follow_redirects=False)
    cookie = r.headers.get("set-cookie", "")
    assert r.status_code == 302
    assert "mnema_session=" in cookie
    assert "secure" in cookie.lower()


def test_auth_cookie_not_secure_when_forwarded_ignored(web, monkeypatch):
    from mnema.core import auth_service
    monkeypatch.setenv("API_TOKEN", "sekrit")
    auth_service.create_user("boss", "correct-horse-battery-sh", "admin")
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    r = web.post("/auth/login",
                 data={"username": "boss", "password": "correct-horse-battery-sh"},
                 headers={"X-Forwarded-Proto": "https",
                          "Origin": "http://testserver"},
                 follow_redirects=False)
    assert "secure" not in r.headers.get("set-cookie", "").lower()
