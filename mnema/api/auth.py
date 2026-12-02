"""Вход оператора (API_TOKEN cookie) — аут, изъятый из периметра."""
from __future__ import annotations

import os

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()

@router.get("/auth/login", response_class=HTMLResponse)
def auth_login(request: Request, token: str = ""):
    """Одностраничный вход оператора: проверяет token, ставит cookie,
    перенаправляет на начальную. Только при включённом API_TOKEN."""
    if not os.environ.get("API_TOKEN", "").strip():
        return RedirectResponse("/", status_code=302)
    import secrets
    expected = os.environ["API_TOKEN"].strip()
    if not (token and secrets.compare_digest(token, expected)):
        return HTMLResponse(
            "<h3>Mnema: вход</h3><form method=get>"
            "<input name=token type=password placeholder=token> "
            "<button>Войти</button></form>", status_code=401)
    resp = RedirectResponse("/", status_code=302)
    # Secure при https (reverse-proxy с TLS): cookie не утечёт в plaintext;
    # на чистом http (доверенная сеть/dev) flag губит вход — включаем
    # только если сам вход был по TLS.
    resp.set_cookie("mnema_token", expected, httponly=True, samesite="lax",
                    secure=(request.url.scheme == "https"),
                    max_age=30 * 24 * 3600)
    return resp
