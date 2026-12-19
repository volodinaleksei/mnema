"""Управление учётками (только админ — гейт в middleware main.py): список,
создание, роль, блокировка, сброс пароля.

Все ручки — серверные формы с hidden-csrf (как /settings). Смена пароля
отзывает ВСЕ сессии цели; при сбросе собственного пароля админ тоже
разлогинивается (осознанно: сброс после компрометации должен гасить чужие
входы). В открытом режиме (машинные ключи не заданы) учётки не заводятся:
режим доверенной сети и так открыт, а полу-поддержка «люди без машинного
ключа» сломала бы конвейер и deploy-guard — отказ явный, 409."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from ..core import auth_service
from ..core.db import get_session
from ..core.models import USER_ROLES, User
from .common import (CSRF_COOKIE, SESSION_COOKIE, csrf_ok, csrf_token,
                     request_scheme, templates)

router = APIRouter()


def _list_users() -> list[User]:
    with get_session() as s:
        return list(s.scalars(select(User).order_by(User.id)).all())


def _render(request: Request, users: list[User],
            errors: list[str] | None = None, status_code: int = 200):
    token = csrf_token(request)
    resp = templates.TemplateResponse(request, "users.html", {
        "request": request, "users": users, "csrf": token,
        "errors": errors or [],
        "me_id": getattr(request.state, "user_id", None)})
    resp.status_code = status_code
    # cookie обязателен: hidden-поле и double-submit должны совпадать,
    # иначе первый POST с холодной страницы отваливался 400 (аудит 12.2026)
    resp.set_cookie(CSRF_COOKIE, token, httponly=False, samesite="lax",
                    secure=(request_scheme(request) == "https"))
    return resp


def _guard_open_mode(request: Request) -> None:
    """В открытом режиме (ни одного машинного ключа) учётки не создаются:
    «пользователи без машинного ключа» — наполовину поддерживаемый режим
    (внутренние ручки web-bot остаются открытыми, deploy-guard слепнет)."""
    if not auth_service.machine_configured():
        raise HTTPException(
            409, "авторизация не включена: задайте API_TOKEN или "
                 "INTERNAL_API_TOKEN — учётки заводятся только под ней")


@router.get("/users", response_class=HTMLResponse)
def web_users(request: Request):
    return _render(request, _list_users())


@router.post("/users/create")
async def web_user_create(request: Request):
    form = await request.form()
    if not csrf_ok(request, form):
        raise HTTPException(400, "CSRF-токен не совпал")
    try:
        _guard_open_mode(request)
    except HTTPException as e:
        return _render(request, await run_in_threadpool(_list_users),
                       errors=[e.detail], status_code=e.status_code)
    username = str(form.get("username") or "").strip()
    role = str(form.get("role") or "").strip()
    password = str(form.get("password") or "")
    try:
        user = await run_in_threadpool(auth_service.create_user, username,
                                       password, role)
    except ValueError as e:
        return _render(request, await run_in_threadpool(_list_users),
                       errors=[str(e)], status_code=422)
    # событие в журнал настроек не идёт (не ключ) — только аудит в логе
    auth_service.log.info("user created: %s role=%s by %s",
                          user.username, user.role, request.state.actor)
    return RedirectResponse("/users", status_code=303)


def _own_id(request: Request, uid: int) -> bool:
    """True, если админ действует против собственной учётки (защита от
    самоблокировки/саморазжалования)."""
    me = getattr(request.state, "user_id", None)
    return me is not None and int(me) == uid


@router.post("/users/{uid}/role")
async def web_user_role(request: Request, uid: int):
    form = await request.form()
    if not csrf_ok(request, form):
        raise HTTPException(400, "CSRF-токен не совпал")
    if _own_id(request, uid):
        return _render(request, await run_in_threadpool(_list_users),
                       errors=["Нельзя менять собственную роль"],
                       status_code=409)
    role = str(form.get("role") or "").strip()
    if role not in USER_ROLES:
        return _render(request, await run_in_threadpool(_list_users),
                       errors=["роль: " + " или ".join(USER_ROLES)],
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
    if _own_id(request, uid):
        return _render(request, await run_in_threadpool(_list_users),
                       errors=["Нельзя блокировать собственную учётку"],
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
        return _render(request, await run_in_threadpool(_list_users),
                       errors=[str(e)], status_code=422)
    # сессии цели отозваны set_password. Свой сброс честно отправляет на
    # вход (своя сессия тоже отозвана); чужой — сессия админа жива,
    # возвращаемся к списку (аудит 12.2026: раньше админа разлогинивало
    # всегда, оставляя осиротевшую валидную сессию в БД).
    if _own_id(request, uid):
        resp = RedirectResponse("/auth/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp
    return RedirectResponse("/users", status_code=303)
