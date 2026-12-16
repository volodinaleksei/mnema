"""Настройки: REST (/api/settings*) и страницы /settings с CSRF."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select

from ..core import settings
from ..core.db import get_session
from ..core.models import SettingsAudit
from .common import (csrf_ok as _csrf_ok, log, recent_settings_audit as _recent_settings_audit,
                     render_settings as _render_settings, settings_actor as _settings_actor,
                     settings_after_change as _settings_after_change)

router = APIRouter()

class SettingsPatch(BaseModel):
    values: dict[str, str] = {}
    secrets: dict[str, str] = {}
    clear_secrets: list[str] = []

@router.get("/api/settings")
def api_settings():
    """Эффективные настройки, источник и маска секретов."""
    return settings.describe()


@router.patch("/api/settings")
def api_settings_patch(body: SettingsPatch, request: Request):
    try:
        updated = settings.apply(values=body.values, secrets=body.secrets,
                                 clear_secrets=body.clear_secrets,
                                 actor=_settings_actor(request))
    except settings.SettingsError as e:
        return JSONResponse({"detail": e.errors}, status_code=422)
    _settings_after_change(updated)
    return {"ok": True, "updated": updated, "settings": settings.describe()}


@router.delete("/api/settings/{key}")
def api_settings_reset(key: str, request: Request):
    try:
        updated = settings.reset([key], actor=_settings_actor(request))
    except settings.SettingsError as e:
        return JSONResponse({"detail": e.errors}, status_code=422)
    _settings_after_change(updated)
    return {"ok": True, "updated": updated, "settings": settings.describe()}


@router.get("/api/settings/audit")
def api_settings_audit(limit: int = 50):
    limit = max(1, min(limit, 500))
    with get_session() as s:
        rows = s.scalars(select(SettingsAudit)
                         .order_by(SettingsAudit.ts.desc(), SettingsAudit.id.desc())
                         .limit(limit)).all()
        return [{"key": r.key, "old_value": r.old_value,
                 "new_value": r.new_value, "actor": r.actor,
                 "ts": r.ts.isoformat() if r.ts else None} for r in rows]

@router.get("/settings", response_class=HTMLResponse)
def web_settings(request: Request):
    return _render_settings(request, ok=request.query_params.get("ok") == "1")


@router.post("/settings", response_class=HTMLResponse)
async def web_settings_save(request: Request):
    form = await request.form()
    if not _csrf_ok(request, form):
        return HTMLResponse("CSRF-токен не совпал; обновите страницу",
                            status_code=400)
    values: dict[str, str] = {}
    secrets_updates: dict[str, str] = {}
    clears: list[str] = []
    draft: dict[str, str] = {}
    for spec in settings.SPECS:
        if spec.secret:
            raw = str(form.get(f"secret__{spec.name}") or "")
            if raw.strip():
                secrets_updates[spec.name] = raw
            if str(form.get(f"clear__{spec.name}") or "").lower() in (
                    "1", "on", "true"):
                clears.append(spec.name)
            continue
        if spec.name not in form:
            continue
        raw = str(form.get(spec.name) or "")
        draft[spec.name] = raw
        current, _ = settings.effective(spec.name)
        if raw != current:
            values[spec.name] = raw
    try:
        def _apply():
            updated = settings.apply(values=values, secrets=secrets_updates,
                                     clear_secrets=clears,
                                     actor=_settings_actor(request))
            # после apply — в том же потоке: _settings_after_change дёргает
            # APScheduler (иначе блокирует все htmx-опросы)
            _settings_after_change(updated)
            return updated
        updated = await run_in_threadpool(_apply)
    except settings.SettingsError as e:
        return _render_settings(request, 400, errors=e.errors, draft=draft)
    return RedirectResponse("/settings?ok=1", status_code=303)


@router.post("/settings/reset", response_class=HTMLResponse)
async def web_settings_reset(request: Request):
    form = await request.form()
    if not _csrf_ok(request, form):
        return HTMLResponse("CSRF-токен не совпал; обновите страницу",
                            status_code=400)
    key = str(form.get("key") or "")
    if not key:
        return _render_settings(request, 400,
                                errors=[{"key": "key", "error": "не выбран ключ"}])
    try:
        def _reset():
            updated = settings.reset([key], actor=_settings_actor(request))
            # threadpool по той же причине, что и в web_settings_save выше
            _settings_after_change(updated)
            return updated
        updated = await run_in_threadpool(_reset)
    except settings.SettingsError as e:
        return _render_settings(request, 400, errors=e.errors)
    return RedirectResponse("/settings?ok=1", status_code=303)
