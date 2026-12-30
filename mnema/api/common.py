"""Общая инфраструктура api: шаблоны и Jinja-фильтры, CSRF-хелперы,
ссылки noVNC, служебные хелперы настроек. Используется всеми роутерами
(аудит 12.2026: раньше всё это было в api/main.py на 2200+ строк)."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from ..core import settings
from ..core import vnc as vnc_svc
from ..core.db import get_session
from ..core.models import Job, ReviewRequest, SettingsAudit
from ..core.notify import NotifyService
from ..core.schedule import plural_ru
from ..core.tz import (app_tz_label, fmt_local, local_utc_offset,
                       now_local_input)
from ..core.log_setup import setup_logging

# человеко-читаемые подписи статусов встречи (бейджи и тултипы календаря)
STATUS_LABELS = {
    "scheduled": "Запланирована", "launching": "Запуск",
    "recording": "Идёт запись", "processing": "Обработка",
    "awaiting_llm": "Ожидает ИИ-обработку",
    "awaiting_review": "Ожидает уточнения", "done": "Завершена",
    "failed": "Ошибка", "cancelled": "Отменена", "uploading": "Загрузка",
    "pending": "Ожидает", "complete": "Завершена", "upload": "Архив",
    "configured": "Настроено", "misconfigured": "Ошибка настройки",
    "not_configured": "Не настроено", "needs_review": "Нужно уточнение",
    "two_voices": "Два голоса в фрагменте",
}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)

log = setup_logging("api")

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

def header_token(request: Request) -> str:
    """Токен из машинного заголовка: X-API-Key или Bearer (без cookie!)."""
    auth = request.headers.get("authorization", "")
    return (request.headers.get("x-api-key")
            or (auth[7:] if auth.lower().startswith("bearer ") else "")
            or "").strip()


def token_ok(request: Request) -> bool:
    """Проверка МАШИННОГО ключа API_TOKEN (X-API-Key / Bearer). Пустой
    API_TOKEN = ключ не задан = False (открытый режим опознаётся middleware
    по machine_configured(), а не здесь). Раньше сюда же принималась cookie
    mnema_token, в которой лежал сам API_TOKEN: утечка cookie = компрометация
    ключа, отзыв был невозможен (аудит 12.2026)."""
    import secrets
    token = os.environ.get("API_TOKEN", "").strip()
    supplied = header_token(request)
    if not token or not supplied:
        return False
    # compare_digest по str бросает TypeError на не-ASCII (заголовки
    # декодируются latin-1): байты из X-API-Key давали 500 вместо 401
    return secrets.compare_digest(supplied.encode("utf-8", "replace"),
                                  token.encode("utf-8", "replace"))


def machine_token_ok(request: Request) -> bool:
    """Несёт ли запрос ВАЛИДНЫЙ машинный ключ (API_TOKEN или
    INTERNAL_API_TOKEN). Аудит 12.2026: CSRF-гейт раньше снимал проверку по
    одному НАЛИЧИЮ заголовка x-api-key/bearer — даже неверного, что
    кросс-сайтовой странице с cookie оператора давало бы обход CSRF
    (подставив мусорный заголовок). Проверка — только по факту совпадения
    ключа; при не заданных ключах (open-режим) — False (там CSRF и не
    применяется: сессии пользователей в открытом режиме не заводятся)."""
    import secrets
    supplied = header_token(request)
    if not supplied:
        return False
    for env_name in ("API_TOKEN", "INTERNAL_API_TOKEN"):
        expected = os.environ.get(env_name, "").strip()
        if expected and secrets.compare_digest(
                supplied.encode("utf-8", "replace"),
                expected.encode("utf-8", "replace")):
            return True
    return False


def authenticated(request: Request) -> bool:
    """Есть ли у запроса личность: машинный ключ/внутренний токен обработаны
    middleware, человек — валидная сессия. Открытый режим — тоже True."""
    return bool(getattr(request.state, "actor", ""))


def actor_name(request: Request) -> str:
    """Кто действовал (created_by/answered_by/actor): username, «token» для
    машинного API_TOKEN, «operator» в открытом режиме."""
    return getattr(request.state, "actor", "") or "operator"


def sidebar_counts() -> dict[str, int]:
    """Счётчики для бокового меню: ожидающие уточнения и активные записи.

    Меню не должно падать из-за БД: любая ошибка -> нули (badge не показывается).
    """
    counts = {"reviews": 0, "active": 0}
    try:
        with get_session() as s:
            counts["reviews"] = int(
                s.scalar(select(func.count()).select_from(ReviewRequest)
                         .where(ReviewRequest.status == "pending")) or 0)
            counts["active"] = int(
                s.scalar(select(func.count()).select_from(Job)
                         .where(Job.status.in_(("launching", "recording")))) or 0)
    except Exception:  # noqa: BLE001
        return {"reviews": 0, "active": 0}
    return counts


templates.env.globals["sidebar_counts"] = sidebar_counts


def human_size(n):
    if not n:
        return "?"
    size = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if size < 1024 or unit == "ТБ":
            return f"{size:.1f} {unit}".replace(".0 ", " ")
        size /= 1024


def human_duration(seconds):
    if seconds is None:
        return "?"
    total = int(round(float(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m} мин {s} с"
    if m:
        return f"{m} мин {s} с"
    return f"{s} с"


def _fmt_iso_local(value, fmt: str = "%d.%m.%Y %H:%M") -> str:
    """ISO-строка (например, probe.checked_ts из /api/capabilities) -> МСК."""
    if not value:
        return "—"
    try:
        return fmt_local(dt.datetime.fromisoformat(str(value)), fmt)
    except (TypeError, ValueError):
        return str(value)


templates.env.filters["msk"] = lambda v: fmt_local(v)
templates.env.filters["msk_iso"] = _fmt_iso_local
templates.env.filters["human_duration"] = human_duration
templates.env.filters["msk_sec"] = lambda v: fmt_local(v, "%d.%m.%Y %H:%M:%S")
templates.env.filters["human_size"] = human_size
templates.env.filters["dt_local"] = lambda v: (
    fmt_local(v, "%Y-%m-%dT%H:%M") if v else "")
templates.env.filters["hm"] = lambda v: (
    fmt_local(v, "%H:%M") if v else "")


def stats_text(stats: dict | None) -> str:
    """Match_stats профиля в человеко-читаемом виде (вместо сырого dict)."""
    if not stats:
        return "—"
    labels = [("confirmed", "подтверждено"), ("auto_confirmed", "авто"),
              ("enrollments", "записей"), ("backfill_clusters", "кластеров в эталоне")]
    parts = [f"{lbl}: {stats[key]}" for key, lbl in labels if stats.get(key)]
    event_labels = {"reverify_done": "перепроверка",
                    "reverify_failed": "ошибка перепроверки",
                    "profile_reembed": "пересборка эталона"}
    for ev, mark in event_labels.items():
        info = stats.get(ev)
        if isinstance(info, dict) and info.get("ts"):
            parts.append(f"{mark}: {info['ts'][:16].replace('T', ' ')} ({info.get('detail', '')})")
    return "; ".join(parts) or "—"


templates.env.globals["stats_text"] = stats_text
templates.env.globals["app_tz_label"] = app_tz_label
templates.env.globals["local_utc_offset"] = local_utc_offset
templates.env.globals["now_local_input"] = now_local_input
templates.env.globals["plural_ru"] = plural_ru
templates.env.globals["status_label"] = status_label
# Человеко-читаемые причины сбоев и рекомендации (общие с письмами уведомлений).
from ..core.email_render import action_ru, reason_ru
templates.env.globals["reason_ru"] = reason_ru
templates.env.globals["action_ru"] = action_ru


# --- CSRF: защита браузерной сессии (cookie mnema_session) --------------------
# Угроза (аудит 12.2026): cross-site форма/подзапрос с cookie оператора —
# POST /presets/add, /jobs/create, /jobs/{id}/delete|rename|leave|rerun-llm,
# /jobs/import-ics и cookie-auth вызовы /api/* не проверяли CSRF (в отличие
# от /settings). SameSite=Lax уже не отправляет cookie на cross-site POST;
# для запросов, несущих mnema_session (сессия вошедшего), дополнительно
# требуем same-origin (браузер шлёт Origin на любом POST) или double-submit
# cookie mnema_csrf против hidden-поля/заголовка X-CSRF-Token.
# Не браузерная сессия — проходит без CSRF: запросы без mnema_session (curl,
# web-bot, open-режим) и клиенты с явным X-API-Key/Bearer в заголовке.
CSRF_COOKIE = "mnema_csrf"
# cookie браузерной сессии пользователя (значение — raw-токен из
# auth_service.create_session; в БД лежит только его sha256)
SESSION_COOKIE = "mnema_session"


def csrf_token(request: Request) -> str:
    import secrets
    return request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)


def csrf_match(request: Request, supplied: str) -> bool:
    import secrets
    cookie = request.cookies.get(CSRF_COOKIE, "")
    if not cookie or not supplied:
        return False
    # сравнение по байтам (как в token_ok): заголовки декодируются latin-1,
    # не-ASCII в str-сравнении compare_digest давал TypeError -> 500 вместо
    # fail-closed 403 (аудит 12.2026)
    return secrets.compare_digest(cookie.encode("utf-8", "replace"),
                                  supplied.encode("utf-8", "replace"))


def csrf_ok(request: Request, form) -> bool:
    """Проверка для серверно-рендеренных форм (hidden-поле csrf)."""
    return csrf_match(request, str(form.get("csrf", "")))


def same_origin(request: Request) -> bool:
    """Origin/Referer, если присутствуют, указывают на этот же origin.

    Сравниваем scheme+host+port, а не только hostname: cookie не привязаны к
    порту, поэтому страница на том же хосте с другим портом иначе проходила
    бы проверку (аудит 12.2026). Схема — через request_scheme(): доверие
    X-Forwarded-Proto только при TRUST_PROXY_HEADERS=1, как и для
    HSTS/Secure-cookie (иначе прямой клиент подделкой заголовка мог бы
    притвориться https при http-проверке origin).
    """
    from urllib.parse import urlparse
    req = request.url
    req_host = (req.hostname or "").lower()
    req_scheme = request_scheme(request)
    req_port = req.port or (443 if req_scheme == "https" else 80)
    for h in ("origin", "referer"):
        v = request.headers.get(h)
        if not v:
            continue
        try:
            u = urlparse(v)
            if not u.scheme or not u.hostname:
                return False
            # u.port бросает ValueError на мусор в порту ('http://x:abc'):
            # парсинг тоже внутри try — иначе 500 вместо fail-closed False
            port = u.port or (443 if u.scheme.lower() == "https" else 80)
        except ValueError:
            return False
        return (u.scheme.lower() == req_scheme
                and (u.hostname or "").lower() == req_host
                and port == req_port)
    return False


def request_scheme(request: Request) -> str:
    """Схема запроса с учётом доверенного reverse-proxy (P3-3).

    X-Forwarded-Proto принимается только при TRUST_PROXY_HEADERS=1: иначе
    прямой клиент подделал бы заголовок и получил HSTS/Secure-cookie поверх
    plaintext (сломал бы себе вход, но и маскировал бы отсутствие TLS).
    Берём первый элемент цепочки и только известные схемы.
    """
    if settings.get_bool("TRUST_PROXY_HEADERS"):
        forwarded = request.headers.get("x-forwarded-proto", "")
        first = forwarded.split(",")[0].strip().lower()
        if first in ("http", "https"):
            return first
    return request.url.scheme


# локальные хосты, для которых Host-заголовка запроса достаточно (dev,
# TestClient, контейнерное имя api): см. vnc_url()
_LOCAL_UI_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "api",
                   "testserver")


def _public_url_host() -> str | None:
    """Хост из MNEMA_PUBLIC_URL, если он задан и указывает не на loopback
    (в т.ч. не на «api»/«localhost» — тестовые/контейнерные имена).
    Иначе None: источник — Host-заголовок запроса."""
    raw = (settings.get("MNEMA_PUBLIC_URL", "") or "").strip()
    if not raw:
        return None
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(raw if "//" in raw else "//" + raw).hostname or "")
    except ValueError:
        return None
    host = host.lower()
    if not host or host in _LOCAL_UI_HOSTS:
        return None
    return host


def vnc_url(request: Request, port: int) -> str:
    """noVNC-ссылка для UI (не для писем). Аудит 12.2026: приоритет —
    MNEMA_PUBLIC_URL (тот же источник, что у ссылок в письмах); Host-заголовок
    запроса — только fallback для локальной разработки (loopback/локальные
    имена хостов). Иначе подменённый Host в открытом режиме отражался бы
    в ссылку на чужой фишинговый noVNC-порт."""
    host = _public_url_host()
    if host is None:
        req_host = (request.url.hostname if request else None) or "localhost"
        req_host = (req_host or "").lower()
        if req_host not in _LOCAL_UI_HOSTS:
            # не локальная разработка и публичный URL не настроен: ссылку на
            # чужой порт по подменённом Host не отдаём (capabilities уже
            # предупреждает о незаданном MNEMA_PUBLIC_URL)
            req_host = "localhost"
        host = req_host
    return f"http://{host}:{port}/vnc.html"


VNC_LIVE_STATUSES = ("ready", "running")


def vnc_payload(request: Request, sess: dict | None) -> str | None:
    """Ссылка noVNC для живой сессии (инициализация — None). Единственная точка
    построения ссылки: статусы и public_port читаются здесь, не в шаблонах."""
    if not sess or sess.get("status") not in VNC_LIVE_STATUSES:
        return None
    return vnc_url(request, sess.get("public_port", vnc_svc.public_port_base()))


def email_vnc_url(base_url: str | None, sess: dict | None) -> str | None:
    """noVNC-ссылка для ПИСЬМА из живой сессии: host и схема — только из
    MNEMA_PUBLIC_URL (ns.base_url), никогда из Host-заголовка запроса
    (аудит 12.2026, раунд 2: в открытом режиме API клиент с подменённым
    Host мог подставить в письмо ссылку на свой фишинговый noVNC-хост).
    Внешний URL не настроен (localhost/api/пусто) — ссылка не выдаётся:
    остальные ссылки письма в этом случае тоже ведут на localhost
    (capabilities предупреждает о незаданном MNEMA_PUBLIC_URL)."""
    if not sess or sess.get("status") not in VNC_LIVE_STATUSES:
        return None
    scheme, sep, rest = (base_url or "").partition("//")
    if not sep:
        # без "//" вся строка — host[:port]/path (scheme-less base)
        rest = scheme
        scheme = ""
    public_host = rest.split(":", 1)[0].split("/", 1)[0] if rest else ""
    if not public_host or public_host in ("localhost", "api"):
        return None
    out_scheme = scheme.rstrip(":") if scheme else "http"
    if out_scheme not in ("http", "https"):
        out_scheme = "http"
    port = sess.get("public_port") or vnc_svc.public_port_base()
    return f"{out_scheme}://{public_host}:{port}/vnc.html"


def settings_actor(request: Request) -> str:
    """Кто изменил настройку: имя вошедшего пользователя/«token»/«operator»."""
    return actor_name(request)


def settings_after_change(updated: list[str]) -> None:
    """Перепланировать cron, если он входит в изменённые ключи."""
    if not any(k in ("SESSION_HEALTHCRON", "ALERT_DIGEST_CRON") for k in updated):
        return
    try:
        from ..core.scheduler import reschedule_cron_jobs
        reschedule_cron_jobs()
    except Exception as e:  # noqa: BLE001 — настройка сохранена, cron поправится рестартом
        log.error("settings: cron reschedule failed: %s", e)



def recent_settings_audit(limit: int = 50):
    with get_session() as s:
        return s.scalars(select(SettingsAudit)
                         .order_by(SettingsAudit.ts.desc(),
                                   SettingsAudit.id.desc())
                         .limit(limit)).all()


def render_settings(request: Request, status_code: int = 200,
                     errors: list[dict] | None = None,
                     ok: bool = False,
                     draft: dict[str, str] | None = None):
    token = csrf_token(request)
    resp = templates.TemplateResponse(request, "settings.html", {
        "request": request, "data": settings.describe(), "csrf": token,
        "errors": errors or [], "ok": ok, "draft": draft or {},
        "audit": recent_settings_audit()})
    resp.status_code = status_code
    resp.set_cookie(CSRF_COOKIE, token, httponly=False, samesite="lax",
                    secure=(request_scheme(request) == "https"))
    return resp

