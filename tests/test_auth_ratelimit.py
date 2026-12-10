"""P3-2: rate-limit неудачных входов POST /auth/login.

Лимит — in-memory на процесс api: N неудач с одного IP за окно -> 429 с
Retry-After; успешный вход сбрасывает счётчик; окно и лимит настраиваются
AUTH_LOGIN_MAX_ATTEMPTS / AUTH_LOGIN_WINDOW_S.
"""
import os
import threading

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-auth-rl")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-auth-rl")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-auth-rl.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

TOKEN = "sekrit"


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
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setenv("API_TOKEN", TOKEN)
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def clock(monkeypatch):
    """Управляемое монотонное время лимитера (без sleep в тестах)."""
    from mnema.api import auth
    state = {"now": 1000.0}
    monkeypatch.setattr(auth, "_monotonic", lambda: state["now"])
    return state


def _login(c, token):
    return c.post("/auth/login", data={"token": token},
                  follow_redirects=False)


def test_login_limit_blocks_after_max_failures(client, monkeypatch, clock):
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    for _ in range(3):
        assert _login(client, "bad").status_code == 401
    r = _login(client, "bad")
    assert r.status_code == 429
    assert 1 <= int(r.headers["Retry-After"]) <= 300
    assert r.headers.get("cache-control") == "no-store"
    # верный токен тоже не принимается, пока окно не истекло
    r_ok = _login(client, TOKEN)
    assert r_ok.status_code == 429
    assert "mnema_token" not in r_ok.headers.get("set-cookie", "")


def test_login_limit_window_expires(client, monkeypatch, clock):
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "60")
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 429
    clock["now"] += 61
    r = _login(client, TOKEN)
    assert r.status_code == 302
    assert "mnema_token" in r.headers.get("set-cookie", "")


def test_login_success_resets_failure_counter(client, monkeypatch, clock):
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    assert _login(client, "bad").status_code == 401
    assert _login(client, TOKEN).status_code == 302
    # счётчик сброшен: следующая ошибка — 401, а не 429
    assert _login(client, "bad").status_code == 401
    assert _login(client, TOKEN).status_code == 302


def test_login_limit_is_per_ip(client, monkeypatch, clock):
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    other = TestClient(app, client=("203.0.113.9", 50000))
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 429
    # другой IP не заблокирован своим лимитом
    assert _login(other, "bad").status_code == 401
    assert _login(other, TOKEN).status_code == 302


def test_login_limit_disabled_with_zero_attempts(client, monkeypatch, clock):
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "0")
    for _ in range(20):
        assert _login(client, "bad").status_code == 401


def test_login_limiter_is_thread_safe(monkeypatch):
    from mnema.api import auth
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    errors: list[Exception] = []

    def worker():
        try:
            for _ in range(50):
                auth._record_login_failure("10.0.0.1")
        except Exception as exc:  # noqa: BLE001 — тест фиксирует любую ошибку
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    assert auth._login_retry_after("10.0.0.1") is not None
    # метки не копятся сверх лимита (память не растёт при упорном брутфорсе)
    assert len(auth._login_failures["10.0.0.1"]) <= 5


def test_login_limiter_prunes_expired_ips(clock, monkeypatch):
    from mnema.api import auth
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "60")
    for i in range(100):
        auth._record_login_failure(f"10.0.1.{i}")
    assert len(auth._login_failures) == 100
    clock["now"] += 61
    auth._login_retry_after("10.0.1.0")
    assert auth._login_failures == {}


def test_login_limit_registry_defaults_are_safe():
    from mnema.core.registry import KEY_INDEX
    max_attempts = KEY_INDEX["AUTH_LOGIN_MAX_ATTEMPTS"]
    window = KEY_INDEX["AUTH_LOGIN_WINDOW_S"]
    assert int(max_attempts.default) > 0
    assert int(window.default) > 0
    assert "0 = лимит выключен" in max_attempts.if_empty
