"""Вход оператора (API_TOKEN cookie) — аут, изъятый из периметра."""
from __future__ import annotations

import math
import os
import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..core.registry import KEY_INDEX
from .common import request_scheme

router = APIRouter()

_LOGIN_HTML = (
    "<h3>Mnema: вход</h3>"
    "<form method=post action=/auth/login>"
    "<input name=token type=password autocomplete=off placeholder=token> "
    "<button>Войти</button></form>"
)

_RATE_LIMITED_HTML = (
    "<h3>Mnema: вход</h3>"
    "<p>Слишком много неудачных попыток входа. Повторите позже.</p>"
)

# P3-2: in-memory лимит неудачных входов с одного IP. Состояние живёт в
# процессе api (один uvicorn-воркер). За reverse-proxy request.client.host —
# адрес прокси, поэтому лимит фактически общий: это останавливает брутфорс,
# но при распределённой атаке может на время закрыть вход всем. Доверять
# X-Forwarded-For нельзя (заголовок подделывается клиентом). Лимит
# настраивается AUTH_LOGIN_MAX_ATTEMPTS (0 = выключен) и AUTH_LOGIN_WINDOW_S.
_DEFAULT_MAX_ATTEMPTS = 10
_DEFAULT_WINDOW_S = 300.0
_MAX_TRACKED_IPS = 4096

_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()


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
    """Удаляет истёкшие IP и ограничивает размер словаря (защита от утечки
    памяти при потоке попыток с разных адресов). Вызывается под _login_lock."""
    cutoff = now - window
    stale = [ip for ip, stamps in _login_failures.items()
             if not stamps or stamps[-1] <= cutoff]
    for ip in stale:
        del _login_failures[ip]
    while len(_login_failures) > _MAX_TRACKED_IPS:
        oldest = min(_login_failures, key=lambda ip: _login_failures[ip][-1])
        del _login_failures[oldest]


def _login_retry_after(ip: str) -> int | None:
    """Сколько секунд ждать (Retry-After) или None, если попытка разрешена."""
    limit, window = _login_limits()
    if limit <= 0:
        return None
    now = _monotonic()
    with _login_lock:
        _prune_locked(now, window)
        stamps = [t for t in _login_failures.get(ip, ())
                  if t > now - window]
        if stamps:
            _login_failures[ip] = stamps
        if len(stamps) < limit:
            return None
        return max(1, math.ceil(stamps[0] + window - now))


def _record_login_failure(ip: str) -> None:
    limit, window = _login_limits()
    if limit <= 0:
        return
    now = _monotonic()
    with _login_lock:
        _prune_locked(now, window)
        stamps = [t for t in _login_failures.get(ip, ())
                  if t > now - window]
        # при достижении лимита новые метки не копим: счётчик уже насыщен,
        # а Retry-After считается от самой старой попытки окна
        if len(stamps) < limit:
            stamps.append(now)
        _login_failures[ip] = stamps


def _reset_login_failures(ip: str) -> None:
    with _login_lock:
        _login_failures.pop(ip, None)


def reset_login_rate_limit() -> None:
    """Сброс состояния лимитера (тесты/смена конфигурации)."""
    with _login_lock:
        _login_failures.clear()


def _client_ip(request: Request) -> str:
    client = request.client
    return client.host if client and client.host else "unknown"


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@router.get("/auth/login", response_class=HTMLResponse)
def auth_login():
    """Форма входа. Токен НЕ принимается в query string: он попадал бы в
    access-логи, историю браузера и Referer. Только POST-форма."""
    if not os.environ.get("API_TOKEN", "").strip():
        return _no_store(RedirectResponse("/", status_code=302))
    return _no_store(HTMLResponse(_LOGIN_HTML, status_code=200))


@router.post("/auth/login", response_class=HTMLResponse)
async def auth_login_post(request: Request):
    """Проверяет token из формы и ставит httponly-cookie.

    Неудачные попытки с одного IP ограничены (P3-2): при превышении —
    429 с Retry-After, без подсказок о причине отказа. Успешный вход
    сбрасывает счётчик этого IP.
    """
    if not os.environ.get("API_TOKEN", "").strip():
        return _no_store(RedirectResponse("/", status_code=302))
    ip = _client_ip(request)
    retry_after = _login_retry_after(ip)
    if retry_after is not None:
        resp = HTMLResponse(_RATE_LIMITED_HTML, status_code=429)
        resp.headers["Retry-After"] = str(retry_after)
        return _no_store(resp)
    import secrets
    form = await request.form()
    token = str(form.get("token") or "")
    expected = os.environ["API_TOKEN"].strip()
    if not (token and secrets.compare_digest(token, expected)):
        _record_login_failure(ip)
        return _no_store(HTMLResponse(_LOGIN_HTML, status_code=401))
    _reset_login_failures(ip)
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie("mnema_token", expected, httponly=True, samesite="lax",
                    secure=(request_scheme(request) == "https"),
                    max_age=30 * 24 * 3600)
    return _no_store(resp)
