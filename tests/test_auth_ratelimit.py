"""Rate-limit неудачных входов POST /auth/login (P3-2 + аудит 12.2026).

Лимит — in-memory на процесс api: N неудач с одного IP (и против одного
имени) за окно -> 429 с Retry-After; успешный вход сбрасывает счётчики;
окно и лимит настраиваются AUTH_LOGIN_MAX_ATTEMPTS / AUTH_LOGIN_WINDOW_S.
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

USER = "boss"
PW = "correct-passphrase-rl"
TOKEN = "sekrit-machine"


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
    # периметр включает машинный ключ (env-only активация, аудит 12.2026)
    monkeypatch.setenv("API_TOKEN", TOKEN)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    from mnema.core import auth_service
    auth_service.create_user(USER, PW, "admin")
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


def _login(c, password, username=USER, origin="http://testserver"):
    headers = {"Origin": origin} if origin else {}
    return c.post("/auth/login", data={"username": username,
                                       "password": password},
                  headers=headers, follow_redirects=False)


def test_login_limit_blocks_after_max_failures(client, monkeypatch, clock):
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    for _ in range(3):
        assert _login(client, "bad").status_code == 401
    r = _login(client, "bad")
    assert r.status_code == 429
    assert 1 <= int(r.headers["Retry-After"]) <= 300
    assert r.headers.get("cache-control") == "no-store"
    # верный пароль тоже не принимается, пока окно не истекло
    r_ok = _login(client, PW)
    assert r_ok.status_code == 429
    assert "mnema_session" not in r_ok.headers.get("set-cookie", "")


def test_login_limit_keys_are_independent(client, monkeypatch, clock):
    """Счётчики независимы по ключам: насыщенный u:boss не блокирует чужие
    имена, а ключи ip: без меток свободны."""
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 429
    from mnema.api import auth as auth_mod
    # u-ключ требует в _USERNAME_ATTEMPTS_FACTOR раз больше попыток:
    # насыщенный ip-счётчик не должен дёшево залочить известную учётку
    assert auth_mod._login_blocked([f"u:{USER}"]) is None
    for _ in range(auth_mod._USERNAME_ATTEMPTS_FACTOR * 2):
        auth_mod._record_login_failure([f"u:{USER}"])
    assert auth_mod._login_blocked([f"u:{USER}"]) is not None
    assert auth_mod._login_blocked(["u:someone-else"]) is None
    assert auth_mod._login_blocked(["ip:203.0.113.9"]) is None


def test_login_limit_window_expires(client, monkeypatch, clock):
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "60")
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 429
    clock["now"] += 61
    r = _login(client, PW)
    assert r.status_code == 302
    assert "mnema_session" in r.headers.get("set-cookie", "")


def test_login_success_resets_failure_counter(client, monkeypatch, clock):
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    assert _login(client, "bad").status_code == 401
    assert _login(client, PW).status_code == 302
    # счётчик сброшен: следующая ошибка — 401, а не 429
    assert _login(client, "bad").status_code == 401
    assert _login(client, PW).status_code == 302


def test_login_limit_counters_are_isolated_by_key(client, monkeypatch, clock):
    """Счётчики ключей независимы: насыщенный ip/u текущего теста не
    блокирует чужие ключи."""
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 401
    assert _login(client, "bad").status_code == 429
    from mnema.api import auth as auth_mod
    assert auth_mod._login_blocked(["ip:203.0.113.9"]) is None
    # u-ключ: базовый лимит по имени умножается на фактор против lockout-DoS
    assert auth_mod._login_blocked([f"u:{USER}-other"]) is None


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
                auth._record_login_failure(["ip:10.0.0.1"])
        except Exception as exc:  # noqa: BLE001 — тест фиксирует любую ошибку
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    assert auth._login_blocked(["ip:10.0.0.1"]) is not None
    # метки не копятся сверх лимита (память не растёт при упорном брутфорсе)
    assert len(auth._login_failures["ip:10.0.0.1"]) <= 5


def test_login_limiter_prunes_expired_keys(clock, monkeypatch):
    from mnema.api import auth
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "60")
    for i in range(100):
        auth._record_login_failure([f"ip:10.0.1.{i}"])
    assert len(auth._login_failures) == 100
    clock["now"] += 61
    assert auth._login_blocked(["ip:10.0.1.0"]) is None
    assert auth._login_failures == {}


def test_single_ip_cannot_lock_account(clock, monkeypatch):
    """Аудит 12.2026 (lockout-DoS): застрявший по IP брутфорсер не доводит
    u-ключ до порога (фактор×) — известная учётка остаётся доступной."""
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_S", "300")
    from mnema.api import auth
    keys = ["ip:10.9.9.9", "u:victim"]
    for _ in range(50):
        # поток как в auth_login_post: заблокированная попытка не пишется
        if auth._login_blocked(keys) is None:
            auth._record_login_failure(keys)
    assert auth._login_blocked(["ip:10.9.9.9"]) is not None
    assert auth._login_blocked(["u:victim"]) is None


def test_login_limit_registry_defaults_are_safe():
    from mnema.core.registry import KEY_INDEX
    max_attempts = KEY_INDEX["AUTH_LOGIN_MAX_ATTEMPTS"]
    window = KEY_INDEX["AUTH_LOGIN_WINDOW_S"]
    assert int(max_attempts.default) > 0
    assert int(window.default) > 0
    assert "0 = лимит выключен" in max_attempts.if_empty
