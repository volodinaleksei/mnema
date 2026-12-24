"""CSRF-защита браузерной сессии (аудит 12.2026).

Политика mnema/api/main.py: CSRF значим только для запросов с живой
пользовательской сессией (state.user_id проставлен middleware). Для них
требуется same-origin (Origin/Referer) или double-submit cookie mnema_csrf
против X-CSRF-Token/hidden-поля csrf. Клиенты с X-API-Key/Bearer и запросы
без авторизованной личности (open-режим) проходят как есть.
"""
import itertools
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-csrf.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

_users = itertools.count()
USER_PW = "correct-passphrase-for-tests"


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


def session(c, csrf=None):
    """Сымитировать сессию оператора: реальная учётка (admin) + cookie
    mnema_session с живым токеном сессии (+ mnema_csrf)."""
    from mnema.core import auth_service
    user = auth_service.create_user(f"op{next(_users)}", USER_PW, "admin")
    raw = auth_service.create_session(user.id)
    c.cookies.set("mnema_session", raw)
    if csrf:
        c.cookies.set("mnema_csrf", csrf)


VALID_LINK = "https://zoom.us/my/corp.gold?pwd=abc.1"


def _add(c, headers=None, **extra):
    data = {"title": "X", "meeting_link": VALID_LINK}
    data.update(extra)
    return c.post("/presets/add", data=data, headers=headers or {},
                  follow_redirects=False)


def test_get_distributes_csrf_cookie(web):
    r = web.get("/")
    assert r.status_code == 200
    assert "mnema_csrf=" in r.headers.get("set-cookie", "")


def test_cross_origin_form_post_rejected(web):
    session(web)
    r = _add(web, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    from mnema.core.presets_api import list_presets
    assert list_presets() == []


def test_same_host_other_port_rejected(web):
    # cookie не привязаны к порту: same-host другой порт — это другой origin
    session(web)
    r = _add(web, headers={"Origin": "http://testserver:9999"})
    assert r.status_code == 403
    from mnema.core.presets_api import list_presets
    assert list_presets() == []


def test_cross_origin_api_post_does_not_change_settings(web):
    session(web)
    r = web.patch("/api/settings", json={"values": {"LLM_MODEL": "evil-model"}},
                  headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    from mnema.core import settings
    assert settings.effective("LLM_MODEL")[0] != "evil-model"


def test_same_origin_form_post_allowed(web):
    session(web)
    r = _add(web, headers={"Origin": "http://testserver"})
    assert r.status_code == 303


def test_referer_falls_back_for_origin_less(web):
    session(web)
    r = _add(web, headers={"Referer": "http://testserver/jobs"})
    assert r.status_code == 303


def test_cross_site_referer_rejected(web):
    session(web)
    r = _add(web, headers={"Referer": "http://evil.example/form"})
    assert r.status_code == 403
    from mnema.core.presets_api import list_presets
    assert list_presets() == []


def test_no_origin_no_token_rejected(web):
    session(web)
    assert _add(web).status_code == 403
    from mnema.core.presets_api import list_presets
    assert list_presets() == []


def test_double_submit_header_allowed_cross_origin(web):
    session(web, csrf="abc123")
    r = _add(web, headers={"Origin": "http://evil.example",
                           "X-CSRF-Token": "abc123"})
    assert r.status_code == 303


def test_double_submit_header_allowed(web):
    session(web, csrf="abc123")
    assert _add(web, headers={"X-CSRF-Token": "abc123"}).status_code == 303


def test_double_submit_mismatched_rejected(web):
    session(web, csrf="abc123")
    r = _add(web, headers={"X-CSRF-Token": "other"})
    assert r.status_code == 403


def test_without_session_cookie_not_enforced(web):
    # curl/web-bot/тесты: нет cookie сессии — CSRF-проверка не применяется
    assert _add(web).status_code == 303


def test_valid_api_key_header_exempts_csrf(web, monkeypatch):
    """Аудит 12.2026: CSRF-гейт снимается только по ВАЛИДНОМУ машинному
    ключу — presence-only заголовок больше не exempts."""
    monkeypatch.setenv("API_TOKEN", "real-machine-key")
    session(web)
    r = _add(web, headers={"Origin": "http://evil.example",
                           "X-API-Key": "real-machine-key"})
    assert r.status_code == 303


def test_invalid_api_key_header_does_not_exempt_csrf(web, monkeypatch):
    """Раньше любое наличие x-api-key (даже неверного) снимало CSRF:
    кросс-сайтовая страница могла подставить мусорный заголовок и провести
    мутирующий запрос с cookie оператора. Теперь — fail-closed 403."""
    monkeypatch.setenv("API_TOKEN", "real-machine-key")
    session(web)
    r = _add(web, headers={"Origin": "http://evil.example",
                           "X-API-Key": "wrong-key"})
    assert r.status_code == 403
    from mnema.core.presets_api import list_presets
    assert list_presets() == []


def test_invalid_bearer_header_does_not_exempt_csrf(web, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "real-machine-key")
    session(web)
    r = _add(web, headers={"Origin": "http://evil.example",
                           "Authorization": "Bearer wrong-key"})
    assert r.status_code == 403


def test_internal_token_header_exempts_csrf(web, monkeypatch):
    """Валидный INTERNAL_API_TOKEN — тоже машинный ключ: exemption
    (защита от ложных 403 у web-bot, если он шлёт ключ вместе с cookie)."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "bot-key")
    session(web)
    r = _add(web, headers={"Origin": "http://evil.example",
                           "X-API-Key": "bot-key"})
    assert r.status_code == 303


def test_presence_only_api_key_header_open_mode_still_rejected(web,
                                                                monkeypatch):
    """Открытый режим (ключей нет): machine_token_ok() == False, поэтому
    запрос с cookie сессии и мусорным x-api-key CSRF-гейту НЕ exempts.
    (В открытом режиме учётки не заводятся — cookie сессии здесь
    синтетические; поведение fail-closed.)"""
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    session(web)
    r = _add(web, headers={"Origin": "http://evil.example",
                           "X-API-Key": "whatever"})
    assert r.status_code == 403


def test_api_post_with_session_cross_origin_rejected(web):
    session(web)
    r = web.post("/api/jobs", json={"topic": "T", "meeting_link": VALID_LINK},
                 headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_api_post_with_session_double_submit_allowed(web):
    session(web, csrf="abc123")
    r = web.post("/api/jobs", json={"topic": "T", "meeting_link": VALID_LINK},
                 headers={"X-CSRF-Token": "abc123"})
    assert r.status_code != 403


def test_confirm_end_exempt_from_csrf(web):
    # /confirm-end/ самодостаточен (уникальный token в ссылке) — без CSRF
    r = web.post("/confirm-end/whatever")
    assert r.status_code != 403


# --- login-CSRF (аудит 12.2026, раунд 2): /auth/ исключён из CSRF-гейта, ------
# поэтому POST /auth/login проверяет same-origin на уровне роута.

def _login(web, headers=None, **kw):
    data = {"username": "boss", "password": USER_PW}
    data.update(kw)
    return web.post("/auth/login", data=data, headers=headers or {},
                    follow_redirects=False)


def test_login_cross_origin_rejected(web, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    from mnema.core import auth_service
    auth_service.create_user("boss", USER_PW, "admin")
    r = _login(web, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert "mnema_session" not in r.headers.get("set-cookie", "")


def test_login_same_origin_allowed(web, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    from mnema.core import auth_service
    auth_service.create_user("boss", USER_PW, "admin")
    r = _login(web, headers={"Origin": "http://testserver"})
    assert r.status_code == 302
    assert "mnema_session=" in r.headers.get("set-cookie", "")


def test_login_without_origin_rejected(web, monkeypatch):
    """Fail-closed: браузер шлёт Origin на любой form-POST; отсутствие
    Origin/Referer — не свой клиент."""
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    from mnema.core import auth_service
    auth_service.create_user("boss", USER_PW, "admin")
    r = _login(web)
    assert r.status_code == 403
    assert "mnema_session" not in r.headers.get("set-cookie", "")


def test_login_open_mode_no_origin_check(web, monkeypatch):
    """В открытом режиме (ключей нет) POST /auth/login вообще не логинит
    (302 редирект на панель) — same-origin не должен ломать это поведение."""
    r = _login(web)
    assert r.status_code == 302
    assert "mnema_session" not in r.headers.get("set-cookie", "")


def test_pages_use_same_origin_referrer_policy(web):
    # Регрессия: с Referrer-Policy: no-referrer Chromium (проверено 158)
    # сериализует Origin обычного form POST как "null", same_origin() не
    # срабатывает и сохранение настроек падает с 403 "CSRF: чужой origin".
    # same-origin по-прежнему не отправляет referrer на внешние сайты.
    r = web.get("/settings")
    assert r.headers["referrer-policy"] == "same-origin"


def test_login_page_uses_same_origin_referrer_policy(web, monkeypatch):
    # Регрессия: /auth/login выставлял no-referrer, Chromium слал Origin: null
    # на POST входа -> 403 "CSRF: чужой origin", войти было нельзя.
    monkeypatch.setenv("API_TOKEN", "sekrit-machine")
    from mnema.core import auth_service
    auth_service.create_user("boss", USER_PW, "admin")
    r = web.get("/auth/login")
    assert r.status_code == 200
    assert r.headers["referrer-policy"] == "same-origin"
    r2 = _login(web, headers={"Origin": "null"})
    assert r2.status_code == 403


def _bare_request(headers: dict, scheme: str = "http"):
    from starlette.requests import Request
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {"type": "http", "method": "POST", "path": "/presets/add",
             "headers": hdrs, "query_string": b"",
             "server": ("mnema.local", 80 if scheme == "http" else 443),
             "scheme": scheme, "client": ("10.0.0.1", 1234)}
    return Request(scope)


def test_same_origin_distrusts_forwarded_proto(monkeypatch):
    """Аудит 12.2026: same_origin брал X-Forwarded-Proto безусловно, в отличие
    от request_scheme() (доверие только при TRUST_PROXY_HEADERS=1)."""
    from mnema.api.common import same_origin
    request = _bare_request({"host": "mnema.local",
                             "origin": "https://mnema.local",
                             "x-forwarded-proto": "https"}, scheme="http")
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    assert same_origin(request) is False
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    assert same_origin(request) is True


def test_same_origin_without_forwarded_header(monkeypatch):
    from mnema.api.common import same_origin
    request = _bare_request({"host": "mnema.local",
                             "origin": "http://mnema.local"}, scheme="http")
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    assert same_origin(request) is True
    request = _bare_request({"host": "mnema.local",
                             "origin": "http://evil.example"}, scheme="http")
    assert same_origin(request) is False


def test_origin_garbage_port_fails_closed_not_500(web):
    """Аудит 12.2026: u.port бросает ValueError на мусор в порту
    ('http://host:abc') — парсинг целиком внутри try: fail-closed 403,
    а не необработанный 500 в middleware."""
    session(web)
    r = _add(web, headers={"Origin": "http://testserver:abc"})
    assert r.status_code == 403
    from mnema.core.presets_api import list_presets
    assert list_presets() == []
