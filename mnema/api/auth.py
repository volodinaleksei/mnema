"""Вход оператора (API_TOKEN cookie) — аут, изъятый из периметра."""
from __future__ import annotations

import os

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .common import request_scheme

router = APIRouter()

_LOGIN_HTML = (
    "<h3>Mnema: вход</h3>"
    "<form method=post action=/auth/login>"
    "<input name=token type=password autocomplete=off placeholder=token> "
    "<button>Войти</button></form>"
)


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
    """Проверяет token из формы и ставит httponly-cookie."""
    if not os.environ.get("API_TOKEN", "").strip():
        return _no_store(RedirectResponse("/", status_code=302))
    import secrets
    form = await request.form()
    token = str(form.get("token") or "")
    expected = os.environ["API_TOKEN"].strip()
    if not (token and secrets.compare_digest(token, expected)):
        return _no_store(HTMLResponse(_LOGIN_HTML, status_code=401))
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie("mnema_token", expected, httponly=True, samesite="lax",
                    secure=(request_scheme(request) == "https"),
                    max_age=30 * 24 * 3600)
    return _no_store(resp)
