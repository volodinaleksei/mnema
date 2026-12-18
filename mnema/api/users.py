"""Управление учётками (только админ — гейт в middleware main.py): список,
создание, роль, блокировка, сброс пароля.

Все ручки — серверные формы с hidden-csrf (как /settings). Смена пароля
отзывает ВСЕ сессии пользователя (включая текущую админа) — это осознанно:
сброс после компрометации должен гасить чужие входы."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from ..core import auth_service
from ..core.db import get_session
from ..core.models import User
from .common import csrf_ok, csrf_token, templates

router = APIRouter()


def _render(request: Request, errors: list[str] | None = None,
            status_code: int = 200):
    with get_session() as s:
        users = s.scalars(select(User).order_by(User.id)).all()
    resp = templates.TemplateResponse(request, "users.html", {
        "request": request, "users": users, "csrf": csrf_token(request),
        "errors": errors or [],
        "me_id": getattr(request.state, "user_id", None)})
    resp.status_code = status_code
    return resp


@router.get("/users", response_class=HTMLResponse)
def web_users(request: Request):
    return _render(request)


@router.post("/users/create")
async def web_user_create(request: Request):
    form = await request.form()
    if not csrf_ok(request, form):
        raise HTTPException(400, "CSRF-токен не совпал")
    username = str(form.get("username") or "").strip()
    role = str(form.get("role") or "operator").strip()
    password = str(form.get("password") or "")
    try:
        await run_in_threadpool(auth_service.create_user, username,
                                password, role)
    except ValueError as e:
        return _render(request, errors=[str(e)], status_code=422)
    return RedirectResponse("/users", status_code=303)


def _own_or_404(request: Request, uid: int) -> bool:
    """True, если админ действует против собственной учётки (защита от
    самоблокировки/саморазжалования)."""
    return str(uid) == str(getattr(request.state, "user_id", "") or "")


@router.post("/users/{uid}/role")
async def web_user_role(request: Request, uid: int):
    form = await request.form()
    if not csrf_ok(request, form):
        raise HTTPException(400, "CSRF-токен не совпал")
    if _own_or_404(request, uid):
        return _render(request, errors=["Нельзя менять собственную роль"],
                       status_code=409)
    role = str(form.get("role") or "").strip()
    if role not in ("admin", "operator"):
        return _render(request, errors=["роль: admin или operator"],
                       status_code=422)
    user = await run_in_threadpool(auth_service.set_role, uid, role)
    if user is None:
        raise HTTPException(404)
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{uid}/active")
async def web_user_active(request: Request, uid: int):
    form = await request.form()
    if not csrf_ok(request, form):
        raise HTTPException(400, "CSRF-токен не совпал")
    if _own_or_404(request, uid):
        return _render(request, errors=["Нельзя блокировать собственную учётку"],
                       status_code=409)
    active = str(form.get("active") or "").lower() in ("1", "true", "on")
    user = await run_in_threadpool(auth_service.set_active, uid, active)
    if user is None:
        raise HTTPException(404)
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{uid}/password")
async def web_user_password(request: Request, uid: int):
    form = await request.form()
    if not csrf_ok(request, form):
        raise HTTPException(400, "CSRF-токен не совпал")
    new = str(form.get("password") or "")
    try:
        await run_in_threadpool(auth_service.set_password, uid, new)
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        return _render(request, errors=[str(e)], status_code=422)
    # сессии отозваны, включая текущую админа: честно отправляем на вход
    resp = RedirectResponse("/auth/login", status_code=303)
    resp.delete_cookie("mnema_session")
    return resp
