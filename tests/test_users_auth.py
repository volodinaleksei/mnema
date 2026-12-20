"""Интеграция авторизации: учётки, роли, сессии, честный actor (аудит 12.2026).

Периметр включает машинный ключ (API_TOKEN); люди входят логином/паролем
(cookie mnema_session); в открытом режиме (ключей нет) учётки не заводятся.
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
TOKEN = "sekrit-machine"
ORIGIN = {"Origin": "http://testserver"}
CSRF = "csrf-token-for-tests"


@pytest.fixture(autouse=True)
def _clean_auth_env(monkeypatch):
    monkeypatch.delenv("ADMIN_BOOTSTRAP_USER", raising=False)
    monkeypatch.delenv("ADMIN_BOOTSTRAP_PASSWORD", raising=False)
    monkeypatch.delenv("USER_SESSION_TTL_DAYS", raising=False)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Защищённый режим: машинный ключ API_TOKEN задан."""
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
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def open_client(tmp_path, monkeypatch):
    """Открытый режим: ни одного машинного ключа."""
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _mkuser(username="boss", role="admin", pw=PW):
    from mnema.core import auth_service
    return auth_service.create_user(username, pw, role)


def _login(c, username="boss", pw=PW):
    r = c.post("/auth/login", data={"username": username, "password": pw},
               headers={"Origin": "http://testserver"},
               follow_redirects=False)
    assert r.status_code == 302, r.text
    assert "mnema_session=" in r.headers.get("set-cookie", "")
    # любой GET раздаёт mnema_csrf (нужен hidden-полям форм)
    c.get("/")


def _job_via_api(c, meeting_id="9814832999", **kw):
    r = c.post("/api/jobs", json={"meeting_id": meeting_id},
               headers=kw.get("headers", ORIGIN))
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _job_created_by(jid) -> str:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        return s.get(Job, jid).created_by


# ------------------------------------------------------- периметр и личность

def test_open_mode_all_open_actor_operator(open_client):
    """Машинных ключей нет: всё открыто, created_by — «operator»."""
    jid = _job_via_api(open_client)
    assert _job_created_by(jid) == "operator"


def test_open_mode_refuses_user_creation(open_client):
    """Полу-режим «пользователи без машинного ключа» запрещён явно: 409."""
    open_client.cookies.set("mnema_csrf", CSRF)
    r = open_client.post("/users/create", data={
        "username": "boss", "role": "admin", "password": PW, "csrf": CSRF},
        headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 409
    from mnema.core import auth_service
    assert auth_service.get_user_by_name("boss") is None


def test_machine_key_enables_perimeter(client):
    """С ключом без учётных записей человек не войдёт, машина — да."""
    assert client.get("/api/jobs").status_code == 401
    r = client.get("/api/jobs", headers={"X-API-Key": TOKEN})
    assert r.status_code == 200


def test_login_grants_access_and_created_by_is_username(client):
    _mkuser()
    _login(client)
    jid = _job_via_api(client)
    assert _job_created_by(jid) == "boss"


def test_login_token_not_in_cookie(client):
    _mkuser()
    _login(client)
    assert TOKEN not in str(client.cookies.items())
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


def test_machine_created_by_token(client):
    jid = client.post("/api/jobs", json={"meeting_id": "9814832998"},
                      headers={"X-API-Key": TOKEN}).json()["id"]
    assert _job_created_by(jid) == "token"


def test_internal_endpoints_not_opened_by_session(client):
    """Сессионный вход (даже админа) не открывает join-info: только ключ."""
    _mkuser()
    _login(client)
    jid = _job_via_api(client, "9814832997")
    assert client.get(f"/api/jobs/{jid}/join-info").status_code == 401
    assert client.get(f"/api/jobs/{jid}/join-info",
                      headers={"X-API-Key": TOKEN}).status_code == 200


def test_internal_only_key_protects_human_routes(tmp_path, monkeypatch):
    """Только INTERNAL_API_TOKEN: человек входит по сессии, X-API-Key людей
    не авторизует (API_TOKEN пуст)."""
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("API_TOKEN", "")
    monkeypatch.setenv("INTERNAL_API_TOKEN", "bot-only")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    from mnema.core import auth_service
    with TestClient(app) as c:
        u = auth_service.create_user("boss", PW, "admin")
        raw = auth_service.create_session(u.id)
        c.cookies.set("mnema_session", raw)
        assert c.get("/api/jobs").status_code == 200


# ------------------------------------------------------------------ роли

def test_operator_cannot_touch_admin_surfaces(client):
    _mkuser("worker", role="operator")
    _login(client, "worker")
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


def test_operator_ui_hides_admin_only_controls(client):
    _mkuser("worker", role="operator")
    _login(client, "worker")
    mail = client.get("/mail").text
    assert 'id="mail-test"' not in mail
    assert 'id="mail-poll"' not in mail
    assert 'href="/settings"' not in mail
    jobs = client.get("/jobs").text
    assert 'action="/presets/add"' not in jobs
    assert "/presets/" not in jobs


def test_admin_ui_shows_mail_and_preset_controls(client):
    _mkuser()
    _login(client)
    mail = client.get("/mail").text
    assert 'id="mail-test"' in mail and 'id="mail-poll"' in mail
    jobs = client.get("/jobs").text
    assert 'action="/presets/add"' in jobs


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
    _mkuser()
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

def test_bootstrap_creates_admin_at_startup(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setenv("API_TOKEN", TOKEN)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.setenv("ADMIN_BOOTSTRAP_USER", "root")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", PW)
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        assert c.get("/api/jobs").status_code == 401
        r = c.post("/auth/login", data={"username": "root", "password": PW},
                   headers={"Origin": "http://testserver"},
                   follow_redirects=False)
        assert r.status_code == 302
        assert c.get("/api/jobs").status_code == 200


def test_bootstrap_skipped_in_open_mode(tmp_path, monkeypatch):
    """В открытом режиме bootstrap не создаёт учётки (полу-режим запрещён)."""
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.setenv("ADMIN_BOOTSTRAP_USER", "root")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", PW)
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        from mnema.core import auth_service
        assert auth_service.get_user_by_name("root") is None


def test_weak_bootstrap_password_fails_startup(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("API_TOKEN", TOKEN)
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
