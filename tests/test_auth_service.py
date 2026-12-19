"""Юнит-тесты auth_service: хэш пароля, валидации, сессии, bootstrap.

Без HTTP: движок in-memory ставится напрямую (как в остальных тестах БД).
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-as")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-as")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-as.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

PW = "correct-horse-battery"


@pytest.fixture(autouse=True)
def _clean_auth_env(monkeypatch):
    """auth-env не должен течь из окружения разработчика."""
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.delenv("ADMIN_BOOTSTRAP_USER", raising=False)
    monkeypatch.delenv("ADMIN_BOOTSTRAP_PASSWORD", raising=False)
    monkeypatch.delenv("USER_SESSION_TTL_DAYS", raising=False)
    yield


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401 — модели ДО create_all
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    return engine


# ------------------------------------------------------------------ хэш пароля

def test_password_roundtrip(db):
    from mnema.core import auth_service
    h = auth_service.hash_password(PW)
    assert auth_service.verify_password(PW, h) is True


def test_hash_format_and_unique_salt(db):
    from mnema.core import auth_service
    h1 = auth_service.hash_password(PW)
    h2 = auth_service.hash_password(PW)
    assert h1.startswith("scrypt$32768$8$1$")
    assert h1 != h2  # соль случайна каждый раз


def test_verify_rejects_garbage_hashes(db):
    from mnema.core import auth_service
    assert auth_service.verify_password(PW, "") is False
    assert auth_service.verify_password(PW, "garbage") is False
    assert auth_service.verify_password(PW, "argon2$1$2$3$4") is False


def test_verify_rejects_tampered_hash(db):
    from mnema.core import auth_service
    h = auth_service.hash_password(PW)
    assert auth_service.verify_password(PW + "!", h) is False


# ------------------------------------------------------------------ валидации

def test_username_validation(db):
    from mnema.core import auth_service
    assert auth_service.username_problem("anna.p") is None
    assert auth_service.username_problem("a") is not None
    assert auth_service.username_problem("Борщ") is not None
    assert auth_service.username_problem("-lead") is not None
    assert auth_service.username_problem("") is not None


def test_password_min_len_from_registry(db, monkeypatch):
    from mnema.core import auth_service
    monkeypatch.delenv("USER_PASSWORD_MIN_LEN", raising=False)
    assert auth_service.password_problems(PW) == []
    assert auth_service.password_problems("tiny") != []
    monkeypatch.setenv("USER_PASSWORD_MIN_LEN", "3")
    assert auth_service.password_problems("abc") == []


def test_password_max_len_and_control_chars(db):
    from mnema.core import auth_service
    assert auth_service.password_problems("x" * 129) != []
    assert auth_service.password_problems("password\twith-nl") != []


def test_verify_rejects_overlong_password_before_scrypt(db):
    """Аудит 12.2026: CPU-амплитфикация — тело логина ограничено только
    MAX_REQUEST_MB, а пароль длиннее PASSWORD_MAX невалиден по построению:
    scrypt не должен выполняться вовсе."""
    from mnema.core import auth_service
    h = auth_service.hash_password(PW)
    assert auth_service.verify_password("x" * 129, h) is False
    assert auth_service.verify_password("x" * (auth_service.PASSWORD_MAX + 1),
                                        h) is False


# ------------------------------------------------------------------ create_user

def test_create_user_stores_only_hash(db):
    from mnema.core import auth_service
    from mnema.core.db import get_session
    from mnema.core.models import User
    u = auth_service.create_user("boss", PW, "admin")
    with get_session() as s:
        row = s.get(User, u.id)
        assert row.username == "boss" and row.role == "admin"
        assert row.is_active is True
        assert PW not in row.password_hash


def test_create_user_duplicate_rejected(db):
    from mnema.core import auth_service
    auth_service.create_user("boss", PW, "admin")
    with pytest.raises(ValueError):
        auth_service.create_user("boss", PW + "-x", "operator")


def test_create_user_bad_role_rejected(db):
    from mnema.core import auth_service
    with pytest.raises(ValueError):
        auth_service.create_user("boss", PW, "root")


# ---------------------------------------------------------------- authenticate

def test_authenticate_ok_sets_last_login(db):
    from mnema.core import auth_service
    u = auth_service.create_user("boss", PW, "admin")
    got = auth_service.authenticate("boss", PW)
    assert got is not None and got.id == u.id
    assert got.last_login_ts is not None


def test_authenticate_wrong_password_or_name_none(db):
    from mnema.core import auth_service
    auth_service.create_user("boss", PW, "admin")
    assert auth_service.authenticate("boss", "wrong-password-1") is None
    assert auth_service.authenticate("nobody", PW) is None


def test_authenticate_inactive_user_none(db):
    from mnema.core import auth_service
    u = auth_service.create_user("boss", PW, "admin")
    auth_service.set_active(u.id, False)
    assert auth_service.authenticate("boss", PW) is None


# ---------------------------------------------------------------- сессии

def test_session_resolve_revolve(db):
    from mnema.core import auth_service
    u = auth_service.create_user("boss", PW, "admin")
    raw = auth_service.create_session(u.id)
    got = auth_service.resolve_session(raw)
    assert got is not None and got.id == u.id
    assert auth_service.revoke_session(raw) is True
    assert auth_service.resolve_session(raw) is None
    assert auth_service.revoke_session(raw) is True  # повторный отзыв — ok


def test_session_expired(db):
    from mnema.core import auth_service
    u = auth_service.create_user("boss", PW, "admin")
    raw = auth_service.create_session(u.id)
    # TTL клампится снизу до >=1 дня (аудит 12.2026: TTL=0 давал
    # мгновенно истекающие сессии), поэтому истечение эмулируем в БД
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import UserSession
    with get_session() as s:
        sess = s.scalars(select(UserSession)).first()
        sess.expires_ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
        s.commit()
    assert auth_service.resolve_session(raw) is None


def test_session_ttl_clamped_to_min_one_day(db, monkeypatch):
    from mnema.core import auth_service
    monkeypatch.setenv("USER_SESSION_TTL_DAYS", "0")
    assert auth_service.session_ttl_days() >= 1


def test_session_token_hash_not_plaintext_in_db(db):
    from mnema.core import auth_service
    from mnema.core.db import get_session
    from mnema.core.models import UserSession
    u = auth_service.create_user("boss", PW, "admin")
    raw = auth_service.create_session(u.id)
    with get_session() as s:
        row = s.query(UserSession).first()
        assert raw not in row.token_hash
        assert len(row.token_hash) == 64  # sha256 hex


def test_resolve_session_malformed_none(db):
    from mnema.core import auth_service
    assert auth_service.resolve_session("") is None
    assert auth_service.resolve_session("x" * 200) is None


def test_set_password_revokes_all_sessions(db):
    from mnema.core import auth_service
    u = auth_service.create_user("boss", PW, "admin")
    raw = auth_service.create_session(u.id)
    assert auth_service.resolve_session(raw) is not None
    auth_service.set_password(u.id, "another-long-pass")
    assert auth_service.resolve_session(raw) is None
    assert auth_service.authenticate("boss", "another-long-pass") is not None


def test_set_active_false_kills_sessions(db):
    from mnema.core import auth_service
    u = auth_service.create_user("boss", PW, "admin")
    raw = auth_service.create_session(u.id)
    auth_service.set_active(u.id, False)
    assert auth_service.resolve_session(raw) is None


def test_set_role_updates(db):
    from mnema.core import auth_service
    u = auth_service.create_user("boss", PW, "operator")
    got = auth_service.set_role(u.id, "admin")
    assert got is not None and got.role == "admin"


# ---------------------------------------------------------------- bootstrap

def test_bootstrap_admin_creates_when_machine_key_set(db, monkeypatch):
    from mnema.core import auth_service
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_USER", "root")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", PW)
    auth_service.bootstrap_admin()
    u = auth_service.get_user_by_name("root")
    assert u is not None and u.role == "admin"


def test_bootstrap_skipped_when_users_exist(db, monkeypatch):
    from mnema.core import auth_service
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    auth_service.create_user("boss", PW, "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_USER", "root")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", PW)
    auth_service.bootstrap_admin()
    assert auth_service.get_user_by_name("root") is None


def test_bootstrap_inactive_in_open_mode(db, monkeypatch):
    """Без машинных ключей bootstrap не создаёт учётки (полу-режим запрещён)."""
    from mnema.core import auth_service
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.setenv("ADMIN_BOOTSTRAP_USER", "root")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", PW)
    auth_service.bootstrap_admin()
    assert auth_service.user_exists() is False


def test_machine_configured_reads_both_keys(db, monkeypatch):
    from mnema.core import auth_service
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    assert auth_service.machine_configured() is False
    monkeypatch.setenv("INTERNAL_API_TOKEN", "bot")
    assert auth_service.machine_configured() is True


def test_user_exists_false_on_empty_table(db):
    from mnema.core import auth_service
    assert auth_service.user_exists() is False
    auth_service.create_user("boss", PW, "admin")
    assert auth_service.user_exists() is True
