"""Mnema api: REST + веб-интерфейс + APScheduler (6.4).

Аудит 12.2026: main.py был «божественным модулем» на 2200+ строк (82 маршрута,
122 функции). Здесь — только сборка app: lifespan, middlewares (периметр
auth: пользовательские сессии + машинный API_TOKEN + роли, CSRF), OpenAPI,
статика и include роутеров. Роутеры по доменам:

  auth, users, health, jobs, confirm_end, vnc, protocols, planer, mail,
  settings_api, reviews, voices, uploads, web_ui; общие хелперы — common.py,
  раздача файлов с Range — media.py.

Запуск: python -m mnema.api.main
"""
from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..core import auth_service, registry, settings
from ..core.db import Base, get_engine
from ..core.log_setup import install_access_log_redaction, setup_logging
from ..core.planer_sync import PlanerError
from .common import (CSRF_COOKIE, SESSION_COOKIE, csrf_match, header_token,
                     request_scheme, same_origin, machine_token_ok,
                     token_ok,
                     human_duration,  # noqa: F401 — совместимость импортов тестов
                     human_size,  # noqa: F401
                     sidebar_counts as _sidebar_counts,  # noqa: F401
                     email_vnc_url as _email_vnc_url,  # noqa: F401
                     stats_text, templates, log)
from .voices import sample_max_bytes  # noqa: F401 — совместимость импортов тестов
from . import (auth, confirm_end, health, jobs, mail, planer, protocols,
               reviews, settings_api, ui_ai, uploads, users, vnc, voices, web_ui)

log_child = setup_logging("api")  # noqa: F401 — историческое имя модуля логов
# P2-5: токен confirm-end не должен утекать в access-log (json-file на хосте).
install_access_log_redaction()


def _alembic_upgrade_head() -> None:
    """P2-7: миграции при запуске api, а не только в deploy-heredoc: `compose
    up` на своём месте раньше оставлял щёлку в старой схеме ("no such
    column" при первом же чтении). Включается переменной
    ALEMBIC_UPGRADE_ON_START=1 (стоит в compose для api; в тестах выключено,
    чтобы не тянуть subprocess × 600 тестов). Ошибка миграции роняет старт:
    create_all не добавляет колонки, и api на старой схеме выглядел бы
    здоровым до первого запроса."""
    import subprocess
    import sys
    if os.environ.get("ALEMBIC_UPGRADE_ON_START", "0").strip() != "1":
        return
    root = Path(__file__).resolve().parents[2]
    if not (root / "alembic.ini").exists():
        return
    try:
        r = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                           cwd=str(root), capture_output=True, text=True,
                           timeout=180)
        if r.returncode != 0:
            raise RuntimeError(
                f"alembic upgrade head rc={r.returncode}: "
                f"{(r.stderr or r.stdout or '')[-500:]}")
        log.info("alembic upgrade head: ok")
    except Exception:
        log.exception("alembic upgrade failed")
        raise


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    errors = registry.preflight(exclude=("ZOOM_PROFILE_DIR",))
    if errors:
        for e in errors:
            log.error("preflight error: %s", e)
        raise SystemExit(1)
    _alembic_upgrade_head()
    # Аудит 12.2026 (open mode): при пустых API_TOKEN и INTERNAL_API_TOKEN
    # весь API открыт — внутренние ручки web-bot (пароли Zoom, смена статусов
    # конвейера) доступны любому в сети. Это документированный режим
    # локальной разработки, но на снаружи видимом хосте он опасен: явно
    # предупреждаем в лог при каждом старте.
    if not os.environ.get("API_TOKEN", "").strip() \
            and not os.environ.get("INTERNAL_API_TOKEN", "").strip():
        log.warning(
            "ОТКРЫТЫЙ РЕЖИМ: API_TOKEN и INTERNAL_API_TOKEN не заданы — весь "
            "API (включая join-info с паролями Zoom и смену статусов) открыт "
            "без аутентификации. Для наружного доступа задайте API_TOKEN в "
            ".env и перезапустите api.")
    engine = get_engine()
    Base.metadata.create_all(engine)  # для SQLite-старта; дальше Alembic
    # первый админ из env, пока таблица users пуста (ошибка — валит старт:
    # без админа защищённый UI бесполезен, тихий пропуск это скрыл бы)
    auth_service.bootstrap_admin()
    try:
        from ..core.scheduler import start_default_jobs
        start_default_jobs()
    except Exception as e:  # noqa: BLE001
        log.error("scheduler start failed: %s", e)
    try:
        from ..core.scheduler import reschedule_missed_jobs
        n = reschedule_missed_jobs()
        if n:
            log.info("rescheduled missed jobs: %s", n)
    except Exception as e:  # noqa: BLE001
        log.error("reschedule missed jobs failed: %s", e)
    try:
        from ..core.planer_sync import missing_room_presets
        absent = missing_room_presets()
        if absent:
            log.warning("planer integration: no preset links for rooms: %s — "
                        "POST /api/planer/meetings will return 409 for them", ", ".join(absent))
    except Exception as e:  # noqa: BLE001
        log.error("planer presets check failed: %s", e)
    try:
        from ..core.capabilities import public_links_state
        links = public_links_state()
        if links["state"] == "misconfigured":
            # P2-2: SMTP есть, а ссылки в письмах ведут на localhost — оператор
            # снаружи не откроет confirm-end/протокол; запись при этом идёт.
            log.warning("mail links: %s (MNEMA_PUBLIC_URL=%s)",
                        links["detail"], links["url"])
    except Exception as e:  # noqa: BLE001
        log.error("public url check failed: %s", e)
    yield


app = FastAPI(title="Mnema", version="0.1.0", lifespan=_lifespan)

# --- роутеры по доменам ------------------------------------------------------
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(health.router)
app.include_router(jobs.router)
app.include_router(confirm_end.router)
app.include_router(vnc.router)
app.include_router(protocols.router)
app.include_router(planer.router)
app.include_router(mail.router)
app.include_router(ui_ai.router)
app.include_router(settings_api.router)
app.include_router(reviews.router)
app.include_router(voices.router)
app.include_router(uploads.router)
app.include_router(web_ui.router)
app.add_exception_handler(PlanerError, planer.planer_error_handler)


# --- 404 для веб-страниц: карточка в каркасе UI вместо голого JSON ----------
# /api/* и статика остаются JSON (машинные клиенты); HTML-навигация оператора
# по устаревшей ссылке (встреча удалена, опечатка) видит страницу с навигацией.
@app.exception_handler(StarletteHTTPException)
async def http_exception_html_404(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404 and request.method == "GET" \
            and not request.url.path.startswith(("/api/", "/static/")):
        return templates.TemplateResponse(request, "status_page.html", {
            "request": request, "icon": "🔎", "tone": "warn",
            "title": "Страница не найдена",
            "text": "Проверьте ссылку: возможно, встреча удалена или адрес "
                    "введён с опечаткой."}, status_code=404)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                        headers=getattr(exc, "headers", None))


def _custom_openapi():
    """P1-4: security scheme в OpenAPI — без него Swagger/ReDoc не показывают,
    что при включённой авторизации маршруты требуют ключ (middleware несёт
    спецификацию). Периметр включён только по env: задан API_TOKEN или
    INTERNAL_API_TOKEN (учётки пользователей на включение периметра не
    влияют); изъятия — AUTH_EXEMPT_PREFIXES."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    schema.setdefault("components", {})["securitySchemes"] = {
        "ApiKeyAuth": {
            "type": "apiKey", "in": "header", "name": "X-API-Key",
            "description": "Машинный ключ (значение API_TOKEN сервера). Для "
                           "людей — вход /auth/login. Opt-in по env: требуется, "
                           "только когда задан API_TOKEN или "
                           "INTERNAL_API_TOKEN; изъятия: "
                           "/health, /static/, /auth/, /confirm-end/.",
        },
        "BearerAuth": {
            "type": "http", "scheme": "bearer",
            "description": "Тот же машинный API_TOKEN как Bearer-token.",
        },
        "CookieAuth": {
            "type": "apiKey", "in": "cookie", "name": SESSION_COOKIE,
            "description": "Сессия пользователя: ставит POST /auth/login после "
                           "ввода логина/пароля (TTL USER_SESSION_TTL_DAYS).",
        },
    }
    schema["security"] = [{"ApiKeyAuth": []}, {"BearerAuth": []},
                          {"CookieAuth": []}]
    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi


# --------------------------------------------------- политика периметра
# Изъятия (auth не требуется никогда): /health (compose-healthcheck не знает
# ключа), /static, /auth/ (сам вход), /confirm-end/ (самодостаточный
# уникальный token в ссылке письма). ЕДИНСТВЕННЫЙ источник списка — и для
# auth-гейта, и для CSRF-гейта ниже (дрейф копий разъезжает периметр).
AUTH_EXEMPT_PREFIXES = ("/health", "/static/", "/auth/", "/confirm-end/")

# Пути, недоступные роли operator (гейт здесь, на границе — сами роуты
# проверяют только csrf/валидацию): настройка системы, реестр пресетов,
# учётки, интеграции и управление VNC-стеком.
ADMIN_ONLY_PREFIXES = ("/settings", "/users", "/presets",
                       "/api/settings", "/api/planer/",
                       "/api/mail/test", "/api/mail/poll", "/api/mail/status",
                       "/api/vnc/setup/", "/api/vnc/sessions")

# внутренние ручки web-bot: доступны ТОЛЬКО машинными ключами (API_TOKEN или
# INTERNAL_API_TOKEN), но не пользовательскими сессиями (join-info = пароли
# Zoom, смена статусов конвейера)
_INTERNAL_PATH_RE = re.compile(
    r"^/api/jobs/\d+/(?:join-info|events|status|finished|confirm-end)$"
    r"|^/api/alert$"
    r"|^/api/internal/ui-ai/(?:decide|observe|config)$")


def _internal_token_ok(request: Request) -> bool:
    """Внутренний ключ web-bot. Разбор заголовка общий с API_TOKEN
    (common.header_token): две копии такой логики неминуемо разъезжаются."""
    import secrets
    expected = os.environ.get("INTERNAL_API_TOKEN", "").strip()
    supplied = header_token(request)
    if not expected or not supplied:
        return False
    # не-ASCII из заголовка: str-версия compare_digest бросает TypeError → 500
    return secrets.compare_digest(supplied.encode("utf-8", "replace"),
                                 expected.encode("utf-8", "replace"))


# --- CSRF: защита браузерной сессии (cookie mnema_session) --------------------
# Угроза (аудит 12.2026): cross-site форма/подзапрос с cookie оператора —
# POST /presets/add, /jobs/create, /jobs/{id}/delete|rename|leave|rerun-llm,
# /jobs/import-ics и cookie-auth вызовы /api/* не проверяли CSRF (в отличие
# от /settings). SameSite=Lax уже не отправляет cookie на cross-site POST;
# для запросов, несущих mnema_session (или старый mnema_token), дополнительно
# требуем same-origin (браузер шлёт Origin на любом POST) или double-submit
# cookie mnema_csrf против hidden-поля/заголовка X-CSRF-Token.
# Клиенты с X-API-Key/Bearer и запросы без cookie сессии проходят без CSRF.
# Порядок middleware: add_middleware вставляет в НАЧАЛО списка, поэтому
# последняя добавленная — самая внешняя. Фактический порядок обработки
# запроса: security_headers -> request_size_guard -> api_token_middleware ->
# csrf_middleware -> роут. CSRF работает до auth-периметра и состояние
# личности ей не нужно — гейт по факту cookie-сессии, а не request.state.
@app.middleware("http")
async def csrf_middleware(request: Request, call_next):
    method = request.method.upper()
    path = request.url.path
    # ВАЖНО: проверка должна быть ДО call_next. Иначе роутер успевает
    # создать/удалить встречу, остановить запись или изменить настройки,
    # а 403 только маскирует уже выполненное действие.
    if (method not in ("GET", "HEAD", "OPTIONS")
            and not path.startswith(AUTH_EXEMPT_PREFIXES)
            # Аудит 12.2026: exemption only for a VALID machine key — mere
            # presence of x-api-key/bearer (even invalid) used to bypass CSRF.
            and not machine_token_ok(request)
            and (request.cookies.get(SESSION_COOKIE)
                 or request.cookies.get("mnema_token"))
            and not same_origin(request)
            and not csrf_match(request,
                               request.headers.get("x-csrf-token", ""))):
        # не same-origin: допускаем double-submit по заголовку X-CSRF-Token
        # (JS в base.html добавляет его к fetch/htmx). Hidden-поле csrf
        # проверяют сами form-роуты (common.csrf_ok): чтение form() здесь
        # съело бы поток тела.
        return JSONResponse(
            {"detail": "CSRF: чужой origin; обновите страницу и повторите"},
            status_code=403)
    resp = await call_next(request)
    # cookie нужен UI-JS (voices/reviews/upload шлют X-CSRF-Token из cookie);
    # раздаём на GET/HEAD (кроме /health, /static), если ещё нет — но не
    # переопределяем cookie, которую уже выставил роут (напр. /settings).
    # httponly=False — иначе JS не прочитает.
    if method in ("GET", "HEAD") and CSRF_COOKIE not in request.cookies \
            and not path.startswith(("/health", "/static/")) \
            and not any(h.startswith(f"{CSRF_COOKIE}=")
                        for h in resp.headers.getlist("set-cookie")):
        import secrets
        resp.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(32), httponly=False,
                        samesite="lax",
                        secure=(request_scheme(request) == "https"))
    return resp


# ---------------------------------------------------------- периметр auth
# Авторизация включена ровно когда задан машинный ключ (API_TOKEN или
# INTERNAL_API_TOKEN): env-предикат, БД в горячем пути не участвует.
# Машина: X-API-Key/Bearer (полный доступ). Человек: cookie mnema_session
# (роль admin — всё; operator — встречи/уточнения/голоса, но не
# настройки/пресеты/пользователи). Оба ключа пусты — открытый режим
# (доверенная сеть): всё открыто под актором «operator», учётки не заводятся.
async def _resolve_session(request: Request):
    """Сессия из cookie mnema_session -> User (вне event loop: SQLite)."""
    raw = request.cookies.get(SESSION_COOKIE, "")
    if not raw:
        return None
    return await run_in_threadpool(auth_service.resolve_session, raw)


@app.middleware("http")
async def api_token_middleware(request: Request, call_next):
    """Периметр и роли. request.state.actor/user_id/role — кто действует
    (пустой actor = аноним в защищённом режиме)."""
    path = request.url.path
    if path.startswith("/static/"):
        # статика не несёт секретов и не резолвит личность вообще
        return await call_next(request)
    token_set = bool(os.environ.get("API_TOKEN", "").strip())
    internal_set = bool(os.environ.get("INTERNAL_API_TOKEN", "").strip())
    auth_on = token_set or internal_set
    request.state.auth_on = auth_on
    if _INTERNAL_PATH_RE.match(path):
        if not (internal_set or token_set):
            # ключей нет вообще: весь сервис в открытом режиме (см. ниже
            # ветку не-internal) — внутренние ручки открыты, как и всё
            request.state.actor = "operator"
            request.state.role = "admin"
        # внутренние ручки web-bot — только машинными ключами: при заданном
        # INTERNAL_API_TOKEN UI-токен их не открывает (как раньше); сессионный
        # вход человека не открывает вовсе
        elif internal_set and _internal_token_ok(request):
            request.state.actor = "internal"
            request.state.role = "admin"
        elif not internal_set and token_set and token_ok(request):
            request.state.actor = "token"
            request.state.role = "admin"
        else:
            return JSONResponse(
                {"detail": "недоступно: требуется internal X-API-Key"},
                status_code=401)
    elif not path.startswith(AUTH_EXEMPT_PREFIXES):
        if not auth_on:
            # открытый режим (машинных ключей нет): всё открыто
            request.state.actor = "operator"
            request.state.role = "admin"
        elif token_set and token_ok(request):
            request.state.actor = "token"
            request.state.role = "admin"
        else:
            user = await _resolve_session(request)
            if user is None:
                if path.startswith("/api/") or request.method != "GET":
                    return JSONResponse(
                        {"detail": "недоступно: требуется вход или "
                                   "X-API-Key"}, status_code=401)
                # HTML-навигация (GET) — на страницу входа
                return RedirectResponse("/auth/login", status_code=302)
            request.state.actor = user.username
            request.state.user_id = user.id
            request.state.role = user.role
            if user.role != "admin" \
                    and path.startswith(ADMIN_ONLY_PREFIXES):
                return JSONResponse(
                    {"detail": "недоступно: требуется администратор"},
                    status_code=403)
    else:
        # изъятые пути (/health, /auth/, /confirm-end/): auth не требуется,
        # но личность резолвится best-effort — её читают /health (полный
        # ответ), /auth/profile и лимитер
        if not auth_on:
            request.state.actor = "operator"
            request.state.role = "admin"
        elif token_set and token_ok(request):
            request.state.actor = "token"
            request.state.role = "admin"
        else:
            user = await _resolve_session(request)
            if user is not None:
                request.state.actor = user.username
                request.state.user_id = user.id
                request.state.role = user.role
    # UI-настройки читаются на границе запроса; get() внутри роутов БД не трогает
    await run_in_threadpool(settings.refresh_if_stale)
    return await call_next(request)


# POST чанка архива — единственное изъятие request_size_guard: ручка сама
# читает поток с потолком (uploads._chunk_body_cap) и принимает chunked-тела.
_CHUNK_UPLOAD_PATH_RE = re.compile(r"^/api/uploads/\d+/chunk$")


@app.middleware("http")
async def request_size_guard(request: Request, call_next):
    """Потолок Content-Length обычных запросов: огромный JSON/multipart
    иначе занимает диск/память до валидации в handler. Изъятие — только
    POST чанка архива (/api/uploads/{uid}/chunk): он сам читает поток
    с потолком _chunk_body_cap и принимает chunked-тела. Остальные
    ручки /api/uploads/* (init/finalize/cancel) — мелкий JSON/пустые
    POST и остаются под гардой: без неё init парсил бы сколь угодно
    большое тело в RAM до валидации pydantic.

    Аудит 12.2026 (H3): chunked-тело без Content-Length раньше проходило
    гард целиком (uvicorn размер не ограничивает, FastAPI буферизует всё
    в RAM до валидации). Теперь такие запросы отклоняются 411: у всех
    клиентов стека (web-bot, браузерные формы, httpx, curl) размер
    JSON/формы известен заранее; легитимный стриминг тела — только
    чанки архива на /api/uploads/{uid}/chunk. HTTP/1.0 без
    Content-Length («тело до закрытия соединения») отклоняется по той
    же причине."""
    if request.method.upper() in ("POST", "PUT", "PATCH") \
            and not _CHUNK_UPLOAD_PATH_RE.match(request.url.path):
        raw = request.headers.get("content-length", "")
        if raw.isdigit():
            limit = settings.get_int("MAX_REQUEST_MB", 80) * 1024 * 1024
            if int(raw) > limit:
                return JSONResponse(
                    {"detail": f"Запрос больше {limit // 1024 // 1024} MB"},
                    status_code=413)
        elif request.headers.get("transfer-encoding") \
                or request.scope.get("http_version") == "1.0":
            return JSONResponse(
                {"detail": "Запрос с телом неизвестного размера "
                           "(chunked или HTTP/1.0 без Content-Length) "
                           "не принимается"},
                status_code=411)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Базовые security-заголовки (CSP не ставим: в UI много inline-JS).

    Referrer-Policy именно `same-origin`, а не `no-referrer`: Chromium при
    `no-referrer` сериализует `Origin` обычного form POST как `null` (проверено
    в Chromium 158), из-за чего csrf_middleware отклоняет сохранение настроек,
    создание встречи и остальные формы с `403 CSRF: чужой origin`. При
    `same-origin` браузер шлёт корректный Origin/Referer для своих же страниц,
    но по-прежнему не передаёт referrer на внешние сайты (path и query не
    утекают кросс-сайтом). То же и на страницах /auth/* (auth._no_store).
    """
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    # P3-3: HSTS только на реальном HTTPS (или при доверенном X-Forwarded-Proto
    # за TLS-прокси). На http заголовок сломал бы локальную разработку и
    # заблокировал бы вход по http в доверенной сети на год вперёд.
    if request_scheme(request) == "https":
        resp.headers.setdefault("Strict-Transport-Security",
                                "max-age=15552000; includeSubDomains")
    return resp


# --- статика -----------------------------------------------------------------
STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def main() -> None:
    import uvicorn
    errors = registry.preflight(exclude=("ZOOM_PROFILE_DIR",))
    if errors:
        for e in errors:
            log.error("preflight: %s", e)
    uvicorn.run("mnema.api.main:app", host="0.0.0.0", port=8000, log_level="info")


if __name__ == "__main__":
    main()
