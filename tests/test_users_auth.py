"""Интеграция авторизации: учётки, роли, сессии, честный actor (аудит 12.2026).

API_TOKEN пуст — периметр включает наличие пользователей; машина ходит
заголовком; человек — логином/паролем (cookie mnema_session).
"""
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-u")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-u")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-u.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

PW = "correct-horse-battery"
PW2 = "second-correct-horse-9"
ORIGIN = {"Origin": "http://testserver"}
CSRF = "csrf-token-for-tests"


@pytest.fixture(autouse=True)
def _clean_auth_env(monkeypatch):
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.delenv("ADMIN_BOOTSTRAP_USER", raising=False)
    monkeypatch.delenv("ADMIN_BOOTSTRAP_PASSWORD", raising=False)
    monkeypatch.delenv("USER_SESSION_TTL_DAYS", raising=False)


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
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _mkuser(username="boss", role="admin", pw=PW):
    from mnema.core import auth_service
    return auth_service.create_user(username, pw, role)


def _login(c, username="boss", pw=PW):
    r = c.post("/auth/login", data={"username": username, "password": pw},
               follow_redirects=False)
    assert r.status_code == 302, r.text
    assert "mnema_session=" in r.headers.get("set-cookie", "")
    # любой GET раздаёт mnema_csrf (нужен hidden-полям форм)
    c.get("/")


def _job_via_api(c, meeting_id="9814832999"):
    r = c.post("/api/jobs", json={"meeting_id": meeting_id}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    return r.json()["id"]


# ------------------------------------------------------- периметр и личность

def test_open_mode_actor_is_operator(client):
    """Ни токена, ни учётных записей: всё открыто, created_by — «operator»."""
    jid = _job_via_api(client)
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        assert s.get(Job, jid).created_by == "operator"


def test_users_present_enables_perimeter(client):
    _mkuser()
    assert client.get("/api/jobs").status_code == 401
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and "/auth/login" in r.headers["location"]


def test_login_grants_access_and_created_by_is_username(client):
    _mkuser()
    _login(client)
    jid = _job_via_api(client)
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        assert s.get(Job, jid).created_by == "boss"


def test_login_password_never_in_cookie(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    _mkuser()
    _login(client)
    assert "sekrit-machine" not in str(client.cookies.items())
    assert client.get("/api/jobs").status_code == 200


def test_logout_revokes_session(client):
    _mkuser()
    _login(client)
    raw = client.cookies.get("mnema_session")
    assert client.get("/api/jobs").status_code == 200
    r = client.post("/auth/logout", headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 302
    assert client.get("/api/jobs").status_code == 401
    from mnema.core import auth_service
    assert auth_service.resolve_session(raw) is None


def test_cross_origin_logout_rejected(client):
    _mkuser()
    _login(client)
    r = client.post("/auth/logout", headers={"Origin": "http://evil.example"},
                    follow_redirects=False)
    assert r.status_code == 403


def test_machine_token_full_access_without_users(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    r = client.post("/api/jobs", json={"meeting_id": "9814832998"},
                    headers={"X-API-Key": "sekrit-machine"})
    assert r.status_code == 200
    jid = r.json()["id"]
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        assert s.get(Job, jid).created_by == "token"


def test_internal_endpoints_not_opened_by_session(client, monkeypatch):
    """Сессионный вход (даже админа) не открывает join-info: только ключ."""
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    _mkuser()
    _login(client)
    jid = _job_via_api(client, "9814832997")
    assert client.get(f"/api/jobs/{jid}/join-info").status_code == 401
    assert client.get(f"/api/jobs/{jid}/join-info",
                      headers={"X-API-Key": "sekrit-machine"}).status_code == 200


# ------------------------------------------------------------------ роли

def test_operator_cannot_touch_admin_surfaces(client):
    _mkuser("worker", role="operator")
    _login(client, "worker", pw=PW)
    assert client.get("/settings").status_code == 403
    assert client.get("/users").status_code == 403
    assert client.patch("/api/settings", json={"values": {}},
                        headers=ORIGIN).status_code == 403
    r = client.post("/presets/add", data={
        "title": "X", "meeting_link": "https://zoom.us/my/corp.gold"},
        headers=ORIGIN)
    assert r.status_code == 403
    # но свою работу делает
    r = client.post("/jobs/create",
                    data={"meeting_link": "https://zoom.us/my/corp.gold"},
                    headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303


def test_admin_reaches_admin_surfaces(client):
    _mkuser()
    _login(client)
    assert client.get("/settings").status_code == 200
    assert client.get("/users").status_code == 200


# ------------------------------------------------------------- /users CRUD

def test_admin_creates_user_via_ui(client):
    _mkuser()
    _login(client)
    client.cookies.set("mnema_csrf", CSRF)
    r = client.post("/users/create", data={
        "username": "worker", "role": "operator", "password": PW2,
        "csrf": CSRF}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    from mnema.core import auth_service
    assert auth_service.get_user_by_name("worker") is not None


def test_admin_duplicate_username_422(client):
    _mkuser()
    _login(client)
    client.cookies.set("mnema_csrf", CSRF)
    r = client.post("/users/create", data={
        "username": "boss", "role": "operator", "password": PW2,
        "csrf": CSRF}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 422


def test_create_weak_password_rejected(client):
    _mkuser()
    _login(client)
    client.cookies.set("mnema_csrf", CSRF)
    r = client.post("/users/create", data={
        "username": "worker", "role": "operator", "password": "tiny",
        "csrf": CSRF}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 422
    assert "короче" in r.text


def test_admin_cannot_disable_or_demote_self(client):
    u = _mkuser()
    _login(client)
    client.cookies.set("mnema_csrf", CSRF)
    r = client.post(f"/users/{u.id}/active", data={"active": "0",
                                                   "csrf": CSRF},
                    headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 409
    r2 = client.post(f"/users/{u.id}/role", data={"role": "operator",
                                                  "csrf": CSRF},
                     headers=ORIGIN, follow_redirects=False)
    assert r2.status_code == 409


def test_disable_user_kills_live_session(client):
    u = _mkuser()
    _login(client)
    client.cookies.set("mnema_csrf", CSRF)
    from mnema.core import auth_service
    w = auth_service.create_user("worker", PW2, "operator")
    raw_w = auth_service.create_session(w.id)
    assert auth_service.resolve_session(raw_w) is not None
    r = client.post(f"/users/{w.id}/active", data={"active": "0",
                                                   "csrf": CSRF},
                    headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    assert auth_service.resolve_session(raw_w) is None


def test_admin_reset_password_revokes_sessions(client):
    u = _mkuser()
    _login(client)
    raw = client.cookies.get("mnema_session")
    client.cookies.set("mnema_csrf", CSRF)
    r = client.post(f"/users/{u.id}/password", data={"password": PW2,
                                                     "csrf": CSRF},
                    headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    from mnema.core import auth_service
    # сессия отозвана, cookie снят редиректом: старым токеном не войти
    assert auth_service.resolve_session(raw) is None
    assert client.get("/api/jobs").status_code == 401
    # новый пароль работает
    assert auth_service.authenticate("boss", PW2) is not None


# ------------------------------------------------------ свой пароль (profile)

def test_profile_password_change_flow(client):
    _mkuser()
    _login(client)
    r = client.get("/auth/profile")
    assert r.status_code == 200 and "Смена пароля" in r.text
    csrf_v = client.cookies.get("mnema_csrf")
    assert csrf_v
    r2 = client.post("/auth/password", data={"current": "wrong-pass-111",
                                             "new": PW2, "csrf": csrf_v},
                     follow_redirects=False)
    assert r2.status_code == 401
    r3 = client.post("/auth/password", data={"current": PW, "new": PW2,
                                             "csrf": csrf_v},
                     follow_redirects=False)
    assert r3.status_code == 303
    # текущая сессия заменена новой: доступ остаётся, старый пароль мёртв
    assert client.get("/api/jobs").status_code == 200
    from mnema.core import auth_service
    assert auth_service.authenticate("boss", PW) is None
    assert auth_service.authenticate("boss", PW2) is not None


# ---------------------------------------------------------------- bootstrap

def test_bootstrap_admin_from_env_creates_login(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_BOOTSTRAP_USER", "root")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", PW)
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        assert c.get("/api/jobs").status_code == 401
        r = c.post("/auth/login", data={"username": "root", "password": PW},
                   follow_redirects=False)
        assert r.status_code == 302
        assert c.get("/api/jobs").status_code == 200


def test_weak_bootstrap_password_fails_startup(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_BOOTSTRAP_USER", "root")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", "tiny")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with pytest.raises(ValueError):
        with TestClient(app):
            pass


# ------------------------------------------------------------- answered_by

def test_review_answered_by_from_identity(client):
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    with get_session() as s:
        j = Job(topic="rv", status="awaiting_review")
        s.add(j)
        s.flush()
        s.add(Segment(job_id=j.id, speaker_id="SPEAKER_00",
                      speaker_source="unresolved", needs_review=True,
                      t_start=0.0, t_end=1.0, text="привет"))
        rv = ReviewRequest(job_id=j.id, cluster_label="SPEAKER_00")
        s.add(rv)
        s.commit()
        rid = rv.id
    _mkuser()
    _login(client)
    r = client.post(f"/api/reviews/{rid}",
                    json={"employee_name": "Ivanov I.I.",
                          "create_new": False},
                    headers=ORIGIN)
    assert r.status_code == 200, r.text
    with get_session() as s:
        assert s.get(ReviewRequest, rid).answered_by == "boss"
