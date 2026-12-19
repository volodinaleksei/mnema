"""Учётные записи и сессии (аудит 12.2026).

Пароли — scrypt из stdlib (память-твёрдый, без новых зависимостей); формат
хэша хранит параметры и соль. Токен браузерной сессии — случайные 48 байт;
в БД лежит только sha256 от него, поэтому дамп таблицы не даёт чужих сессий.

До появления модуля «авторизация» = один общий API_TOKEN, который ещё и
кладался в cookie браузера целиком. API_TOKEN остаётся машинным ключом
(X-API-Key/Bearer); люди входят по логину/паролю.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
import os
import re
import secrets

from sqlalchemy import delete, exists, select

from .db import get_session
from .models import USER_ROLES, User, UserSession

log = logging.getLogger("mnema.auth")

# scrypt: n=2^15, r=8, p=1 — ~32 МБ/проверку, десятки мс на CPU 2026 года.
_SCRYPT_N = 32768
_SCRYPT_R = 8
_SCRYPT_P = 1
# 2x от фактической стоимости: OpenSSL сравнивает стоимость памяти строго
# больше maxmem и добавляет в неё длины пароля/соли.
_SCRYPT_MAXMEM = 128 * _SCRYPT_N * _SCRYPT_R * _SCRYPT_P * 2

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
PASSWORD_MAX = 128

# фиктивный хэш для ветки «пользователь не найден»: проверка пароля всё равно
# выполняется scrypt, время ответа не выдаёт существование логина
_DUMMY_HASH: str = ""


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _as_utc(value: dt.datetime) -> dt.datetime:
    """SQLite отдаёт DateTime(timezone=True) наивным UTC — приводим к aware
    перед сравнениями (Postgres вернёт aware, тесты — наивные)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


def hash_password(password: str) -> str:
    raw = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=raw, n=_SCRYPT_N,
                           r=_SCRYPT_R, p=_SCRYPT_P,
                           maxmem=_SCRYPT_MAXMEM)
    return ("scrypt$%d$%d$%d$%s$%s" % (
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(raw).decode(), base64.b64encode(digest).decode()))


def verify_password(password: str, stored: str) -> bool:
    # кап до scrypt: тело логина ограничено только MAX_REQUEST_MB, а scrypt
    # на мегабайтном «пароле» — CPU-амплитфикация (аудит 12.2026). Пароли
    # длиннее PASSWORD_MAX невалидны по построению — False без хэширования.
    if len(password) > PASSWORD_MAX:
        return False
    try:
        scheme, n, r, p, salt_b64, hash_b64 = (stored or "").split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(password.encode("utf-8"),
                                salt=base64.b64decode(salt_b64),
                                n=int(n), r=int(r), p=int(p),
                                maxmem=128 * int(n) * int(r) * int(p) * 2)
        return secrets.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False


def password_problems(password: str) -> list[str]:
    """Валидация пароля при установке (создание/смена/сброс)."""
    from .settings import get_int
    min_len = get_int("USER_PASSWORD_MIN_LEN", 12)
    errors = []
    if len(password) < min_len:
        errors.append(f"пароль короче {min_len} символов")
    if len(password) > PASSWORD_MAX:
        errors.append(f"пароль длиннее {PASSWORD_MAX} символов")
    if re.search(r"[^\x20-\x7e\xa0-\uffff]", password):
        errors.append("пароль содержит управляющие символы")
    return errors


def username_problem(username: str) -> str | None:
    if not USERNAME_RE.match(username or ""):
        return ("имя пользователя: не менее 2 символов, строчные латинские "
                "буквы/цифры/точка/дефис/подчёркивание")
    return None


def machine_configured() -> bool:
    """Машинный ключ задан (API_TOKEN или INTERNAL_API_TOKEN): ТОЛЬКО так
    включается периметр. Открытый режим (оба пусты) — люди не авторизуются,
    учётки не заводятся; полу-режима «пользователи без машинного ключа» нет
    намеренно: иначе внутренние ручки web-bot (join-info = пароли Zoom)
    остались бы открыты анонимам, а deploy-guard без токена ослеп."""
    return bool(os.environ.get("API_TOKEN", "").strip()
                or os.environ.get("INTERNAL_API_TOKEN", "").strip())


def user_exists() -> bool:
    """Есть ли хоть одна учётная запись (включая заблокированные). Ошибки БД
    НЕ проглатываются: на них старт/запрос падают заметно, а не молча
    переходят в «пользователей нет»."""
    with get_session() as s:
        return bool(s.scalar(select(exists().select_from(User))))


def create_user(username: str, password: str, role: str,
                ) -> User:
    """Создание учётки; ValueError — текст безопасен для показа (без деталей
    хэша). Коллизия имени — тоже ValueError."""
    err = username_problem(username)
    if err:
        raise ValueError(err)
    if role not in USER_ROLES:
        raise ValueError("роль: " + " или ".join(USER_ROLES))
    problems = password_problems(password)
    if problems:
        raise ValueError("; ".join(problems))
    user = User(username=username, role=role,
                password_hash=hash_password(password))
    try:
        with get_session() as s:
            s.add(user)
            s.commit()
            s.refresh(user)
    except Exception as e:  # noqa: BLE001 — unique гонки не должны давать 500
        from sqlalchemy.exc import IntegrityError
        if isinstance(e, IntegrityError):
            raise ValueError("пользователь с таким именем уже есть") from None
        raise
    return user


def get_user_by_name(username: str) -> User | None:
    with get_session() as s:
        return s.scalars(select(User).where(
            User.username == (username or "").strip())).first()


def authenticate(username: str, password: str) -> User | None:
    """Проверка пары логин+пароль. Неизвестный логин проверяется против
    фиктивного хэша (то же время), активен ли аккаунт — решает код выше по
    вызову; здесь ещё и is_active: снятый аккаунт не входит."""
    global _DUMMY_HASH
    if not _DUMMY_HASH:  # ленивая инициализация: не тормозить импорт/тесты
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(24))
    user = get_user_by_name((username or "").strip())
    stored = user.password_hash if (user and user.password_hash) else _DUMMY_HASH
    ok = verify_password(password or "", stored)
    if not (user and user.is_active and ok):
        return None
    with get_session() as s:
        fresh = s.scalars(select(User).where(
            User.id == user.id)).first()
        if fresh is None:
            return None
        fresh.last_login_ts = _utcnow()
        s.commit()
        s.refresh(fresh)
        return fresh


def session_ttl_days() -> int:
    from .settings import get_int
    # кламп снизу: 0/отрицательное значение давало мгновенно истекающие
    # сессии и max_age=0 cookie (аудит 12.2026)
    return max(1, get_int("USER_SESSION_TTL_DAYS", 30))


def create_session(user_id: int) -> str:
    """Регистрирует сессию и возвращает raw-токен (только в cookie)."""
    raw = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    now = _utcnow()
    ttl = session_ttl_days()
    with get_session() as s:
        # сбор мёртвых сессий заодно: таблица не разрастается вечно
        s.execute(delete(UserSession).where(UserSession.expires_ts < now))
        s.add(UserSession(token_hash=token_hash, user_id=user_id,
                          expires_ts=now + dt.timedelta(days=ttl)))
        s.commit()
    return raw


def resolve_session(raw_token: str) -> User | None:
    """Живая сессия -> User (роль/активность — текущие из той же транзакции).
    Одна сессия БД на весь разбор: вложенные get_session() на общем
    соединении StaticPool портят чужие транзакции (см. conftest)."""
    if not raw_token or len(raw_token) > 128:
        return None
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    with get_session() as s:
        sess = s.scalars(select(UserSession).where(
            UserSession.token_hash == token_hash)).first()
        if sess is None or sess.revoked_ts is not None:
            return None
        if _as_utc(sess.expires_ts) <= _utcnow():
            s.delete(sess)
            s.commit()
            return None
        user = s.get(User, sess.user_id)
        return user if (user and user.is_active) else None


def revoke_session(raw_token: str) -> bool:
    if not raw_token:
        return False
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    with get_session() as s:
        sess = s.scalars(select(UserSession).where(
            UserSession.token_hash == token_hash)).first()
        if sess is None:
            return False
        if sess.revoked_ts is None:
            sess.revoked_ts = _utcnow()
            s.commit()
        return True


def revoke_all_sessions(user_id: int) -> int:
    """Отзыв живых сессий пользователя (бан/смена пароля)."""
    with get_session() as s:
        rows = s.scalars(select(UserSession).where(
            UserSession.user_id == user_id,
            UserSession.revoked_ts.is_(None))).all()
        now = _utcnow()
        for sess in rows:
            sess.revoked_ts = now
        s.commit()
        return len(rows)


def set_password(user_id: int, new_password: str) -> int:
    """Установка пароля (смена своя/сброс админом) + отзыв прочих сессий
    ОДНОЙ транзакцией: между commit пароля и отзывом сессий crash оставлял
    бы живые сессии после компрометационного сброса (аудит 12.2026).
    Возвращает число отозванных сессий."""
    problems = password_problems(new_password)
    if problems:
        raise ValueError("; ".join(problems))
    with get_session() as s:
        user = s.get(User, user_id)
        if user is None:
            raise KeyError(f"user {user_id}")
        user.password_hash = hash_password(new_password)
        rows = s.scalars(select(UserSession).where(
            UserSession.user_id == user_id,
            UserSession.revoked_ts.is_(None))).all()
        now = _utcnow()
        for sess in rows:
            sess.revoked_ts = now
        s.commit()
        return len(rows)


def set_active(user_id: int, active: bool) -> User | None:
    with get_session() as s:
        user = s.get(User, user_id)
        if user is None:
            return None
        user.is_active = active
        s.commit()
        s.refresh(user)
        if not active:
            revoke_all_sessions(user_id)
        return user


def set_role(user_id: int, role: str) -> User | None:
    if role not in USER_ROLES:
        raise ValueError("роль: " + " или ".join(USER_ROLES))
    with get_session() as s:
        user = s.get(User, user_id)
        if user is None:
            return None
        user.role = role
        s.commit()
        s.refresh(user)
        return user


def bootstrap_admin() -> None:
    """Первый админ из env (ADMIN_BOOTSTRAP_USER/PASSWORD) при пустой таблице
    users. Вызывается из lifespan api. Ошибка конфигурации поднимается: тихий
    пропуск оставил бы систему без админа — старт обязан упасть заметно."""
    configured = machine_configured()
    username = os.environ.get("ADMIN_BOOTSTRAP_USER", "").strip()
    # пароль — как есть: ведущие/хвостовые пробелы значимы и не должны
    # молча отбрасываться (аудит 12.2026)
    password = os.environ.get("ADMIN_BOOTSTRAP_PASSWORD", "")
    if not configured:
        if username or password:
            log.warning("ADMIN_BOOTSTRAP_* заданы, но ни API_TOKEN, ни "
                        "INTERNAL_API_TOKEN не заданы: авторизация выключена "
                        "(открытый режим), bootstrap админа пропущен")
        return
    if not username or not password:
        if not user_exists():
            log.warning("авторизация включена (машинный ключ задан), учётных "
                        "записей нет и ADMIN_BOOTSTRAP_USER/PASSWORD не заданы "
                        "— людям некем входить")
        return
    if user_exists():
        log.info("bootstrap admin: таблица пользователей не пуста — пропущен")
        return
    user = create_user(username, password, "admin")
    log.info("bootstrap admin created: %s", user.username)
