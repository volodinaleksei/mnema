"""Вход/выход пользователя и смена собственного пароля.

Аудит 12.2026: раньше «вход» клал в cookie сам API_TOKEN (30 дней, без
отзыва, один на всех). Теперь люди входят логином/паролем, браузер получает
случайный токен сессии (hash в БД, отзываемый), а API_TOKEN остаётся
машинным ключом в заголовках.
"""
from __future__ import annotations

import math
import os
import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core import auth_service
from ..core.models import User
from ..core.registry import KEY_INDEX
from .common import CSRF_COOKIE, SESSION_COOKIE, csrf_ok, request_scheme

router = APIRouter()

_LOGIN_HTML = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mnema: вход</title>
<style>body{font-family:system-ui,sans-serif;background:#0b0d10;color:#e8ebf0;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.card{background:#151920;border:1px solid #252b35;border-radius:14px;
padding:1.6rem 1.8rem;width:min(92vw,22rem)}
h3{margin:0 0 1rem;font-size:1.15rem}
input{display:block;width:100%;box-sizing:border-box;margin:.45rem 0;
padding:.5rem .7rem;border:1px solid #252b35;border-radius:.55rem;
background:#14171c;color:inherit;font:inherit}
button{width:100%;margin-top:.6rem;padding:.5rem;border:1px solid #2f6fed;
border-radius:.55rem;background:#2f6fed;color:#fff;font:inherit;cursor:pointer}
.err{color:#f47174;font-size:.9rem;margin:0 0 .4rem}</style></head><body>
<form class="card" method=post action=/auth/login>
<h3>Mnema: вход</h3>@@ERR@@
<label>Пользователь<input name=username autocomplete=username required></label>
<label>Пароль<input name=password type=password autocomplete=current-password
 required></label>
<button>Войти</button></form></body></html>"""

_PROFILE_HTML = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mnema: пароль</title>
<style>body{font-family:system-ui,sans-serif;background:#0b0d10;color:#e8ebf0;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.card{background:#151920;border:1px solid #252b35;border-radius:14px;
padding:1.6rem 1.8rem;width:min(92vw,22rem)}
h3{margin:0 0 1rem;font-size:1.15rem}
input{display:block;width:100%;box-sizing:border-box;margin:.45rem 0;
padding:.5rem .7rem;border:1px solid #252b35;border-radius:.55rem;
background:#14171c;color:inherit;font:inherit}
button{width:100%;margin-top:.6rem;padding:.5rem;border:1px solid #2f6fed;
border-radius:.55rem;background:#2f6fed;color:#fff;font:inherit;cursor:pointer}
.err{color:#f47174;font-size:.9rem;margin:0 0 .4rem}
.ok{color:#3ecf8e;font-size:.9rem;margin:0 0 .4rem}
a{color:#5b9dff}</style></head><body>
<form class="card" method=post action=/auth/password>
<h3>Смена пароля</h3>@@MSG@@
<input type=hidden name=csrf value="@@CSRF@@">
<label>Текущий пароль<input name=current type=password
 autocomplete=current-password required></label>
<label>Новый пароль<input name=new type=password autocomplete=new-password
 required></label>
<button>Сменить</button>
<p><a href="/">← Панель</a></p></form></body></html>"""

_RATE_LIMITED_HTML = (
    "<h3>Mnema: вход</h3>"
    "<p>Слишком много неудачных попыток входа. Повторите позже.</p>")

# P3-2: in-memory лимит неудачных входов по IP И по имени аккаунта. Состояние
# живёт в процессе api (один uvicorn-воркер). За reverse-proxy
# request.client.host — адрес прокси, поэтому IP-лимит фактически общий: это
# останавливает брутфорс, но при распределённой атаке может на время закрыть
# вход всем. Доверять X-Forwarded-For нельзя (заголовок подделывается
# клиентом). Лимит настраивается AUTH_LOGIN_MAX_ATTEMPTS (0 = выключен) и
# AUTH_LOGIN_WINDOW_S.
_DEFAULT_MAX_ATTEMPTS = 10
_DEFAULT_WINDOW_S = 300.0
_MAX_TRACKED_KEYS = 4096

# Аудит 12.2026: чисто per-username лимит позволял одному актору вечным
# брутфорсом закрыть вход известной учётке (lockout-DoS). Счётчик по имени
# требует в _USERNAME_ATTEMPTS_FACTOR раз больше попыток: брутфорс всё ещё
# троттлится, а дешёвого lockout'а нет — одна IP-метка насыщается раньше и
# дальнейшие попытки до порога по имени не доходят.
_USERNAME_ATTEMPTS_FACTOR = 10

_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()


def _key_limit(key: str, limit: int) -> int:
    """Порог блокировки для ключа: по IP — базовый лимит, по имени — фактор."""
    if key.startswith("u:"):
        return max(1, limit * _USERNAME_ATTEMPTS_FACTOR)
    return limit


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        raw = str(KEY_INDEX[name].default or "").strip()
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _login_limits() -> tuple[int, float]:
    """(лимит попыток, окно в секундах). 0 попыток — лимит выключен."""
    max_attempts = int(_env_number("AUTH_LOGIN_MAX_ATTEMPTS",
                                   _DEFAULT_MAX_ATTEMPTS))
    window = _env_number("AUTH_LOGIN_WINDOW_S", _DEFAULT_WINDOW_S)
    if window <= 0:
        window = _DEFAULT_WINDOW_S
    return max(0, max_attempts), window


def _monotonic() -> float:
    return time.monotonic()


def _prune_locked(now: float, window: float) -> None:
    """Удаляет истёкшие ключи и ограничивает размер словаря (защита от утечки
    памяти при потоке попыток с разных адресов). Вызывается под _login_lock."""
    cutoff = now - window
    stale = [k for k, stamps in _login_failures.items()
             if not stamps or stamps[-1] <= cutoff]
    for k in stale:
        del _login_failures[k]
    while len(_login_failures) > _MAX_TRACKED_KEYS:
        oldest = min(_login_failures, key=lambda k: _login_failures[k][-1])
        del _login_failures[oldest]


def _login_blocked(keys: list[str]) -> int | None:
    """Сколько секунд ждать (Retry-After) или None, если попытка разрешена."""
    limit, window = _login_limits()
    if limit <= 0:
        return None
    now = _monotonic()
    with _login_lock:
        _prune_locked(now, window)
        worst = 0
        for key in keys:
            stamps = [t for t in _login_failures.get(key, ())
                      if t > now - window]
            if stamps:
                _login_failures[key] = stamps
            key_limit = _key_limit(key, limit)
            if len(stamps) >= key_limit:
                worst = max(worst, math.ceil(stamps[0] + window - now))
        return worst or None


def _record_login_failure(keys: list[str]) -> None:
    limit, window = _login_limits()
    if limit <= 0:
        return
    now = _monotonic()
    with _login_lock:
        _prune_locked(now, window)
        for key in keys:
            stamps = [t for t in _login_failures.get(key, ())
                      if t > now - window]
            key_limit = _key_limit(key, limit)
            # при достижении лимита новые метки не копим: счётчик уже насыщен,
            # а Retry-After считается от самой старой попытки окна
            if len(stamps) < key_limit:
                stamps.append(now)
            _login_failures[key] = stamps


def _reset_login_failures(*keys: str) -> None:
    with _login_lock:
        for key in keys:
            _login_failures.pop(key, None)


def reset_login_rate_limit() -> None:
    """Сброс состояния лимитера (тесты/смена конфигурации)."""
    with _login_lock:
        _login_failures.clear()


def _client_ip(request: Request) -> str:
    client = request.client
    return client.host if client and client.host else "unknown"


def _login_html(err: str = "") -> str:
    return _LOGIN_HTML.replace("@@ERR@@", err)


def _profile_html(msg: str = "", csrf: str = "") -> str:
    return (_PROFILE_HTML.replace("@@MSG@@", msg)
            .replace("@@CSRF@@", csrf))


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    # same-origin, не no-referrer: при no-referrer Chromium шлёт Origin: null
    # на form POST, и вход падает с 403 «CSRF: чужой origin» (аудит 12.2026)
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


def _set_session_cookie(resp, raw_token: str, request: Request):
    ttl_days = auth_service.session_ttl_days()
    resp.set_cookie(SESSION_COOKIE, raw_token, httponly=True, samesite="lax",
                    secure=(request_scheme(request) == "https"),
                    max_age=ttl_days * 24 * 3600)


@router.get("/auth/login", response_class=HTMLResponse)
def auth_login(request: Request):
    """Форма входа. Пароль НЕ принимается в query string: он попадал бы в
    access-логи, историю браузера и Referer. Только POST-форма."""
    if not getattr(request.state, "auth_on", False):
        return _no_store(RedirectResponse("/", status_code=302))
    return _no_store(HTMLResponse(_login_html(), status_code=200))


@router.post("/auth/login", response_class=HTMLResponse)
async def auth_login_post(request: Request):
    """Проверяет пару логин+пароль и ставит httponly-cookie mnema_session.

    Неудачные попытки ограничены (P3-2) по IP и по имени аккаунта: при
    превышении — 429 с Retry-After, без подсказок о причине отказа.
    Успешный вход сбрасывает счётчики.

    Только same-origin (аудит 12.2026): /auth/ исключён из CSRF-гейта, поэтому
    без этой проверки cross-site форма могла бы залогинить жертву в аккаунт
    атакующего (login-CSRF). Браузер шлёт Origin на любой form-POST; API-клиенты
    вход через HTML-форму не используют.
    """
    if not getattr(request.state, "auth_on", False):
        return _no_store(RedirectResponse("/", status_code=302))
    if not _same_origin(request):
        return _no_store(HTMLResponse("CSRF: чужой origin", status_code=403))
    ip = _client_ip(request)
    form = await request.form()
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "")
    keys = [f"ip:{ip}"]
    if username:
        # нормализация та же, что в authenticate: иначе паддинг пробелами
        # создавал бы отдельные бакеты лимитера (аудит 12.2026)
        keys.append(f"u:{username.strip().lower()}")
    retry_after = _login_blocked(keys)
    if retry_after is not None:
        resp = HTMLResponse(_RATE_LIMITED_HTML, status_code=429)
        resp.headers["Retry-After"] = str(retry_after)
        return _no_store(resp)
    user = await _run_auth(auth_service.authenticate, username, password)
    if user is None:
        _record_login_failure(keys)
        return _no_store(HTMLResponse(
            _login_html('<p class="err">Неверное имя или пароль</p>'),
            status_code=401))
    _reset_login_failures(f"ip:{ip}", f"u:{username.strip().lower()}")
    raw = await _run_auth(auth_service.create_session, user.id)
    resp = RedirectResponse("/", status_code=302)
    resp.delete_cookie("mnema_token")  # старый cookie с токеном больше не нужен
    _set_session_cookie(resp, raw, request)
    return _no_store(resp)


async def _run_auth(fn, *args):
    """scrypt и БД — вне event loop: один хэш ~десятки мс, на общем воркере
    это задержало бы каждый живой запрос."""
    from fastapi.concurrency import run_in_threadpool
    return await run_in_threadpool(fn, *args)


@router.post("/auth/logout", response_class=HTMLResponse)
async def auth_logout(request: Request):
    """Отзывает текущую сессию и снимает cookie. Выход — только same-origin
    (браузер шлёт Origin и на form POST): иначе cross-site форма гасила бы
    сессию оператора."""
    if not _same_origin(request):
        return _no_store(HTMLResponse("CSRF: чужой origin", status_code=403))
    raw = request.cookies.get(SESSION_COOKIE, "")
    await _run_auth(auth_service.revoke_session, raw)
    resp = RedirectResponse("/auth/login", status_code=302)
    resp.delete_cookie(SESSION_COOKIE)
    resp.delete_cookie("mnema_token")
    return _no_store(resp)


def _same_origin(request: Request) -> bool:
    from .common import same_origin
    return same_origin(request)


@router.get("/auth/profile", response_class=HTMLResponse)
def auth_profile(request: Request):
    if not getattr(request.state, "auth_on", False):
        return _no_store(RedirectResponse("/", status_code=302))
    msg = ('<p class="ok">Пароль изменён, сессии пересозданы</p>'
           if request.query_params.get("ok") == "1" else "")
    # hidden-поле и cookie должны совпадать уже на холодной странице: иначе
    # первый POST /auth/password отваливался 400 (аудит 12.2026)
    import secrets as _secrets
    token = request.cookies.get(CSRF_COOKIE) or _secrets.token_urlsafe(32)
    resp = HTMLResponse(_profile_html(msg=msg, csrf=csrf_token_value_raw(token)),
                        status_code=200)
    resp.set_cookie(CSRF_COOKIE, token, httponly=False, samesite="lax",
                    secure=(request_scheme(request) == "https"))
    return _no_store(resp)


def csrf_token_value_raw(token: str) -> str:
    import html
    return html.escape(token, quote=True)


def csrf_token_value(request: Request) -> str:
    # экранируем: hidden-поле — единственный источник значения для серверной
    # проверки; кавычки/углы в cookie не должны разрывать разметку
    import html
    return html.escape(request.cookies.get(CSRF_COOKIE, ""), quote=True)


@router.post("/auth/password", response_class=HTMLResponse)
async def auth_password_post(request: Request):
    """Смена своего пароля: текущий обязателен (угонщик с cookie не сможет
    незаметно перехватить учётку). set_password отзывает ВСЕ живые сессии
    пользователя, поэтому входим заново и подменяем cookie."""
    if not getattr(request.state, "auth_on", False):
        return _no_store(RedirectResponse("/", status_code=302))
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        return _no_store(RedirectResponse("/auth/login", status_code=302))
    form = await request.form()
    if not csrf_ok(request, form):
        return _no_store(HTMLResponse("CSRF-токен не совпал; обновите страницу",
                                      status_code=400))
    current = str(form.get("current") or "")
    new = str(form.get("new") or "")
    ok = await _run_auth(_check_current, int(user_id), current)
    if not ok:
        keys = [f"ip:{_client_ip(request)}",
                f"u:{str(request.state.actor or '').strip().lower()}"]
        retry_after = _login_blocked(keys)
        if retry_after is not None:
            resp = HTMLResponse(_RATE_LIMITED_HTML, status_code=429)
            resp.headers["Retry-After"] = str(retry_after)
            return _no_store(resp)
        _record_login_failure(keys)
        return _no_store(HTMLResponse(
            _profile_html(msg='<p class="err">Текущий пароль неверен</p>',
                          csrf=csrf_token_value(request)),
            status_code=401))
    try:
        await _run_auth(auth_service.set_password, int(user_id), new)
    except ValueError as e:
        return _no_store(HTMLResponse(
            _profile_html(msg=f'<p class="err">{e}</p>',
                          csrf=csrf_token_value(request)),
            status_code=422))
    raw = await _run_auth(auth_service.create_session, int(user_id))
    resp = RedirectResponse("/auth/profile?ok=1", status_code=303)
    _set_session_cookie(resp, raw, request)
    return _no_store(resp)


def _check_current(user_id: int, password: str) -> bool:
    from ..core.db import get_session
    with get_session() as s:
        u = s.get(User, user_id)
        stored = u.password_hash if u else ""
    return auth_service.verify_password(password, stored) if stored else False
