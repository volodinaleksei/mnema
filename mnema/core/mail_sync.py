"""Интеграция с почтой: расписание встреч из IMAP (ICS-приглашения).

Модуль опрашивает ящик, находит `text/calendar` (в т.ч. .ics-вложения),
создаёт встречи в Mnema и обрабатывает повторные письма:

    METHOD:REQUEST, SEQUENCE 0  -> создать встречу (created_by=mail)
    METHOD:REQUEST, SEQUENCE 1  -> обновить время/тему/ссылку (scheduled);
                                   если встреча уже launching/recording —
                                   остановить запись и пересоздать встречу
                                   на новое время с тем же UID;
                                   если старая встреча завершена/отменена/
                                   ждёт LLM или ревью — снять UID со старой,
                                   создать новую на новое время (или привязать
                                   к уже заведённой вручную scheduled-встрече)
    METHOD:CANCEL               -> отменить ещё не начатую / идущую встречу

Настройки — только env (см. registry.py, блок mail). Пароль не логируется.
Состояние опроса (UIDVALIDITY, последний UID, итог) — `DATA_DIR/mail_state.json`,
поэтому рестарт api не перечитывает старые письма. Дедупликация событий —
`jobs.ics_uid`: тот же UID из письма обновляет ту же встречу.

Ссылка Zoom берётся из ICS `URL` (так присылает portal.example.ru), затем из
DESCRIPTION/LOCATION/SUMMARY, затем из тела письма. Если ссылки нет, но
`LOCATION` совпадает с комнатой из `config/planer_rooms.json`, берётся
ссылка/пароль пресета (тот же маппинг, что у портала планёрок).

Участники приглашения (ATTENDEE с CUTYPE=INDIVIDUAL: имя + почта + PARTSTAT)
сохраняются в `jobs.attendees_json` — задел для будущей рассылки протоколов.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import email
import email.policy
import email.utils
import hashlib
import html
import imaplib
import json
import logging
import os
import re
import ssl
import threading
import time
from pathlib import Path
from typing import Iterator

from sqlalchemy import select

from . import settings
from .db import get_session
from .jobs_api import (_KEEP, _clean_attendees, cancel_job, create_job,
                       update_job)
from .models import Job, SessionEvent
from .scheduler import parse_ics
from .secrets_store import get_pwd
from .tz import fmt_local
from .validation import EVENT_DETAIL_MAX, clip_str
from .zoom_link import extract_meeting_id, link_valid, normalize_join_link

log = logging.getLogger("mnema.mail")

MAIL_CREATED_BY = "mail"
# статусы, из которых CANCEL письма ещё имеет смысл (совпадает с planer_sync)
CANCEL_STATUSES = ("scheduled", "launching", "recording", "uploading")
# для этих статусов перенос письмом = остановить текущую запись и создать
# новую встречу на новое время (с тем же UID)
RESCHEDULE_RUNNING_STATUSES = ("launching", "recording")
# статусы, в которых старая встреча уже не идёт и её запись/обработка не
# прерывается: перенос письмом создаёт новую встречу на будущее время (UID
# снимается со старой), а не теряется как mail_update_ignored
RESCHEDULE_DETACH_STATUSES = ("done", "failed", "cancelled",
                              "awaiting_llm", "awaiting_review")
# учётки/сущности, ЧЬИ встречи не «ручные» (привязка письма к ним не нужна):
# почта, планёрочный портал, ics-импорт, разделение записи. created_by ручных
# встреч — имя оператора или «operator»/«token» (акторы периметра 12.2026),
# поэтому фильтр исключающий: allowlist литералов ("web","api") молча
# перестал бы находить ручные встречи после смены атрибуции
INTEGRATION_CREATED_BY = (MAIL_CREATED_BY, "planer", "ics", "split")
# защита памяти: огромное письмо (видео-вложение) не парсим
MAX_MESSAGE_BYTES = 25 * 1024 * 1024
# перманентно падающее письмо (битый парсинг/баг обработки) не должно
# навсегда останавливать опрос ящика: после стольких попыток UID
# пропускаем (аудит 12.2026 H2). Транзиентные ошибки ретраятся как раньше.
UID_MAX_ATTEMPTS = 3
_RESULT_KEYS = ("messages", "events", "imported", "updated", "cancelled",
                "skipped", "errors")

_HTML_BLOCK_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_HREF_RE = re.compile(r'href\s*=\s*["\']([^"\']+)["\']', re.I)
_ZOOM_URL_RE = re.compile(
    r"(?:https?://)?[\w.-]*zoom\.us/(?:j|wc|my)/[^\s<>\"']+", re.I)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_poll_lock = threading.Lock()
_last_poll_monotonic = 0.0


@dataclasses.dataclass(frozen=True)
class MailConfig:
    enabled: bool
    host: str
    port: int
    security: str
    user: str
    password: str
    mailbox: str
    senders: tuple[str, ...]
    topic_matches: str
    topic_not_matches: str
    room_matches: str
    room_not_matches: str
    poll_min: int
    initial_days: int
    max_per_poll: int
    mark_seen: bool
    past_grace_min: int

    @property
    def account_key(self) -> str:
        """Отпечаток подключения: смена ящика/сервера сбрасывает last_uid."""
        raw = "|".join((self.host, str(self.port), self.security,
                        self.user, self.mailbox))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------ config

def _truthy(name: str, default: str = "0") -> bool:
    return settings.get_bool(name, default not in ("0", "false", "no", "off", ""))


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = (settings.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("mail: %s=%r is not a number, using %s", name, raw, default)
        return default
    return max(minimum, value)


def _security() -> str:
    value = (settings.get("MAIL_IMAP_SECURITY", "ssl") or "ssl").strip().lower()
    if value not in ("ssl", "starttls", "none"):
        log.warning("mail: unknown MAIL_IMAP_SECURITY=%r, using ssl", value)
        return "ssl"
    return value


_ADDR_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}$")
_warned_bad_senders: set[str] = set()


def _normalize_senders(raw: str) -> tuple[str, ...]:
    """Разобрать allowlist: адреса целиком и домены вида ``@example.ru``.

    Всё, что не является адресом или доменом (голые подстроки вроде
    ``example.ru``), отбрасывается: подстрочный матч по заголовку позволял
    подделать отправителя (P2-4).
    """
    out: list[str] = []
    bad: list[str] = []
    for part in re.split(r"[,;]", raw or ""):
        item = part.strip().lower()
        if not item:
            continue
        if item.startswith("@"):
            if _DOMAIN_RE.match(item[1:]):
                out.append(item)
                continue
        elif _ADDR_RE.match(item):
            out.append(item)
            continue
        bad.append(item)
    if bad:
        unknown = [item for item in bad if item not in _warned_bad_senders]
        _warned_bad_senders.update(bad)
        if unknown:
            log.warning(
                "mail: MAIL_IMAP_SENDERS entries ignored (need an email "
                "address or @domain): %s", ", ".join(unknown))
    return tuple(dict.fromkeys(out))


# ------------------------------------------------------------------ filters
# Regexp-гейты (как макросы MATCHES/NOT_MATCHES в Zabbix): отдельная пара на
# тему встречи (SUMMARY, при пустом — тема письма) и отдельная на комнату
# (ICS LOCATION). MATCHES — пусто ⇒ не фильтруем; непусто ⇒ создаём только
# совпавшее. NOT_MATCHES — непусто ⇒ НЕ создаём при совпадении. Битый regexp
# считается несовпадением (fail-closed: встречу не создаём).
_filter_re_cache: dict[str, re.Pattern | None] = {}


def _compile_filter(pattern: str) -> re.Pattern | None:
    """Скомпилировать фильтр-регулярку с кэшем; None — некомпилируема."""
    if pattern in _filter_re_cache:
        return _filter_re_cache[pattern]
    try:
        compiled: re.Pattern | None = re.compile(pattern)
    except re.error as e:
        log.warning("mail: invalid filter regexp %r: %s — treated as no-match",
                    pattern[:120], e)
        compiled = None
    _filter_re_cache[pattern] = compiled
    return compiled


def _filter_allow(pattern: str, value: str, field: str) -> tuple[bool, str]:
    """MATCHES: пустой паттерн — пропускаем; иначе только совпадение."""
    if not pattern:
        return True, ""
    compiled = _compile_filter(pattern)
    if compiled is None or not compiled.search(value or ""):
        return False, f"{field} не совпала с фильтром MATCHES"
    return True, ""


def _filter_deny(pattern: str, value: str, field: str) -> tuple[bool, str]:
    """NOT_MATCHES: пустой паттерн — не исключаем; совпадение — исключаем."""
    if not pattern:
        return True, ""
    compiled = _compile_filter(pattern)
    if compiled is None:
        return False, f"{field}: фильтр NOT_MATCHES не разобран (битый regexp)"
    if compiled.search(value or ""):
        return False, f"{field} исключена фильтром NOT_MATCHES"
    return True, ""


def _event_allowed(cfg: MailConfig, *, topic: str,
                   room: str) -> tuple[bool, str]:
    """Проверить оба гейта (тема, комната). True — встречу можно создать."""
    for pattern, value, field, deny in (
            (cfg.topic_matches, topic, "тема", False),
            (cfg.topic_not_matches, topic, "тема", True),
            (cfg.room_matches, room, "комната", False),
            (cfg.room_not_matches, room, "комната", True)):
        ok, reason = (_filter_deny if deny
                      else _filter_allow)(pattern, value, field)
        if not ok:
            return False, reason
    return True, ""


def _filter_errors(cfg: MailConfig) -> list[str]:
    """Имена непустых фильтров с некомпилируемым regexp (fail-closed)."""
    out: list[str] = []
    for name, pattern in (
            ("MAIL_TOPIC_MATCHES", cfg.topic_matches),
            ("MAIL_TOPIC_NOT_MATCHES", cfg.topic_not_matches),
            ("MAIL_ROOM_MATCHES", cfg.room_matches),
            ("MAIL_ROOM_NOT_MATCHES", cfg.room_not_matches)):
        if pattern and _compile_filter(pattern) is None:
            out.append(name)
    return out


def load_config() -> MailConfig:
    security = _security()
    host = (settings.get("MAIL_IMAP_HOST", "").strip()
            or settings.get("SMTP_HOST", "").strip())
    default_port = 993 if security == "ssl" else 143
    port = _env_int("MAIL_IMAP_PORT", default_port, minimum=1)
    senders = _normalize_senders(settings.get("MAIL_IMAP_SENDERS", ""))
    return MailConfig(
        enabled=_truthy("MAIL_SCAN") and bool(host),
        host=host,
        port=port,
        security=security,
        user=settings.get("MAIL_IMAP_USER", "").strip(),
        password=settings.get("MAIL_IMAP_PASSWORD", ""),
        mailbox=(settings.get("MAIL_IMAP_MAILBOX", "INBOX").strip()
                 or "INBOX"),
        senders=senders,
        topic_matches=(settings.get("MAIL_TOPIC_MATCHES", "").strip()),
        topic_not_matches=(settings.get("MAIL_TOPIC_NOT_MATCHES", "").strip()),
        room_matches=(settings.get("MAIL_ROOM_MATCHES", "").strip()),
        room_not_matches=(settings.get("MAIL_ROOM_NOT_MATCHES", "").strip()),
        poll_min=_env_int("MAIL_POLL_MIN", 5, minimum=1),
        initial_days=_env_int("MAIL_INITIAL_DAYS", 7, minimum=0),
        max_per_poll=_env_int("MAIL_MAX_PER_POLL", 50, minimum=1),
        mark_seen=_truthy("MAIL_MARK_SEEN"),
        past_grace_min=_env_int("MAIL_PAST_GRACE_MIN", 30, minimum=0),
    )


# ------------------------------------------------------------------ state

def _state_path() -> Path:
    from .paths import mail_state_path
    return mail_state_path()


def _read_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state: dict) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    except OSError as e:
        log.warning("mail: failed to save state %s: %s", path, e)


def _parse_ts(value) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _record_test(ok: bool, detail: str) -> None:
    """Сохранить итог «Проверить подключение» в state.

    Проверка не читает письма, поэтому не подменяет результат опроса; но
    успешная проверка после исправления настроек должна снять устаревшую
    ошибку последнего опроса (см. status → stale_error).
    """
    try:
        state = _read_state()
        state.update({
            "last_test_ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            "last_test_ok": bool(ok),
            "last_test_detail": str(detail)[:500],
        })
        _write_state(state)
    except Exception as e:  # noqa: BLE001 — результат проверки важнее записи
        log.warning("mail: failed to save test result: %s", e)


def status() -> dict:
    """Публичный снимок настроек/последнего опроса (без пароля)."""
    cfg = load_config()
    state = _read_state()
    last_check = state.get("last_check_ts")
    last_result = state.get("last_result")
    if not isinstance(last_result, dict):
        last_result = {}
    last_check_local = None
    if last_check:
        try:
            last_check_local = fmt_local(
                dt.datetime.fromisoformat(str(last_check)))
        except (TypeError, ValueError):
            last_check_local = str(last_check)
    last_test = state.get("last_test_ts")
    last_test_local = None
    if last_test:
        try:
            last_test_local = fmt_local(dt.datetime.fromisoformat(str(last_test)))
        except (TypeError, ValueError):
            last_test_local = str(last_test)
    # Успешная проверка подключения после неудачного опроса снимает ошибку:
    # оператор уже исправил настройки, а следующий опрос ещё не прошёл.
    stale_error = False
    if state.get("last_error") and state.get("last_test_ok"):
        test_ts = _parse_ts(last_test)
        poll_ts = _parse_ts(last_check)
        try:
            stale_error = bool(test_ts and (poll_ts is None or test_ts >= poll_ts))
        except TypeError:  # naive/aware из старого файла — не сравниваем
            stale_error = False
    return {
        "configured": cfg.enabled,
        "enabled": cfg.enabled,
        "host": cfg.host or None,
        "port": cfg.port,
        "security": cfg.security,
        "user": cfg.user or None,
        "mailbox": cfg.mailbox,
        "senders": list(cfg.senders),
        "topic_matches": cfg.topic_matches,
        "topic_not_matches": cfg.topic_not_matches,
        "room_matches": cfg.room_matches,
        "room_not_matches": cfg.room_not_matches,
        "filter_errors": _filter_errors(cfg),
        "poll_min": cfg.poll_min,
        "initial_days": cfg.initial_days,
        "max_per_poll": cfg.max_per_poll,
        "mark_seen": cfg.mark_seen,
        "past_grace_min": cfg.past_grace_min,
        "has_password": bool(cfg.password),
        "last_check_ts": last_check,
        "last_check_local": last_check_local,
        "last_ok": state.get("last_ok"),
        "last_error": None if stale_error else state.get("last_error"),
        "stale_error": stale_error,
        "last_test_ts": last_test,
        "last_test_local": last_test_local,
        "last_test_ok": state.get("last_test_ok"),
        "last_test_detail": state.get("last_test_detail"),
        "last_result": last_result,
    }


# ------------------------------------------------------------------ imap

_warned_plaintext_imap = False


@contextlib.contextmanager
def _imap_connection(cfg: MailConfig) -> Iterator[imaplib.IMAP4]:
    global _warned_plaintext_imap
    if cfg.security == "none" and cfg.user and cfg.password \
            and not _truthy("MAIL_IMAP_ALLOW_PLAINTEXT"):
        # Аудит 12.2026: симметрично SMTP (AUTH без STARTTLS запрещён
        # fail-closed): логин паролем открытым текстом — только с явного
        # подтверждения оператора, иначе ящик не опрашиваем.
        raise RuntimeError(
            f"IMAP {cfg.host}:{cfg.port} без шифрования "
            "(MAIL_IMAP_SECURITY=none) и заданы MAIL_IMAP_USER/"
            "MAIL_IMAP_PASSWORD: логин открытым текстом запрещён — "
            "используйте ssl/starttls или явно разрешите "
            "MAIL_IMAP_ALLOW_PLAINTEXT=1")
    if cfg.security == "none" and cfg.user and not _warned_plaintext_imap:
        # plaintext остаётся opt-in оператора — но молча логин
        # паролем в открытом виде быть не должен
        _warned_plaintext_imap = True
        log.warning("mail: MAIL_IMAP_SECURITY=none — логин %s и письма "
                    "ходят по сети без шифрования; включите ssl/starttls",
                    cfg.user)
    if cfg.security == "ssl":
        conn = imaplib.IMAP4_SSL(cfg.host, cfg.port, timeout=30,
                                 ssl_context=ssl.create_default_context())
    else:
        conn = imaplib.IMAP4(cfg.host, cfg.port, timeout=30)
        if cfg.security == "starttls":
            conn.starttls(ssl_context=ssl.create_default_context())
    try:
        if cfg.user:
            typ, data = conn.login(cfg.user, cfg.password)
            if typ != "OK":
                raise RuntimeError(f"LOGIN: {typ} {data!r}"[:300])
        typ, data = conn.select(cfg.mailbox, readonly=not cfg.mark_seen)
        if typ != "OK":
            raise RuntimeError(
                f"SELECT {cfg.mailbox}: {typ} {data!r}"[:300])
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


def _imap_date(value: dt.date) -> str:
    # IMAP требует английские месяцы независимо от локали процесса
    return f"{value.day:02d}-{_MONTHS[value.month - 1]}-{value.year:04d}"


def _uidvalidity(conn: imaplib.IMAP4) -> int:
    try:
        typ, data = conn.response("UIDVALIDITY")
        if typ == "UIDVALIDITY" and data and data[0]:
            return int(data[0])
    except (imaplib.IMAP4.error, ValueError, TypeError):
        pass
    return 0


def _search_uids(conn: imaplib.IMAP4, cfg: MailConfig,
                 state: dict) -> list[int]:
    uidvalidity = _uidvalidity(conn)
    prev = int(state.get("uid_validity") or 0)
    last_uid = int(state.get("last_uid") or 0)
    if uidvalidity and prev and uidvalidity != prev:
        log.info("mail: UIDVALIDITY %s -> %s, rescanning mailbox",
                 prev, uidvalidity)
        last_uid = 0
    if uidvalidity:
        state["uid_validity"] = uidvalidity
    if last_uid:
        criteria = ("UID", f"{last_uid + 1}:*")
    elif cfg.initial_days > 0:
        since = dt.date.today() - dt.timedelta(days=cfg.initial_days)
        criteria = ("SINCE", _imap_date(since))
    else:
        criteria = ("ALL",)
    typ, data = conn.uid("SEARCH", *criteria)
    if typ != "OK":
        raise RuntimeError(f"UID SEARCH: {typ} {data!r}"[:300])
    raw = data[0] if data else b""
    if isinstance(raw, str):
        raw = raw.encode()
    uids = sorted({int(x) for x in (raw or b"").split() if x.isdigit()})
    # UID n:* всегда включает последнее письмо, даже если его UID < n
    return [uid for uid in uids if uid > last_uid]


def _fetch_raw(conn: imaplib.IMAP4, uid: int) -> bytes | None:
    """BODY.PEEK[] — не ставит \\Seen (в отличие от RFC822)."""
    typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if typ != "OK":
        raise RuntimeError(f"UID FETCH {uid}: {typ} {data!r}"[:300])
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 \
                and isinstance(item[1], bytes):
            return item[1]
    return None


def _fetch_size(conn: imaplib.IMAP4, uid: int) -> int | None:
    """Размер письма по RFC822.SIZE до скачивания тела; None — не отдалось.

    Память: без этой проверки письмо с огромным вложением скачивалось
    целиком и только потом отбрасывалось по MAX_MESSAGE_BYTES.
    """
    try:
        typ, data = conn.uid("FETCH", str(uid), "(RFC822.SIZE)")
        if typ != "OK" or not data:
            return None
        head = data[0]
        if isinstance(head, tuple):
            head = head[0]
        if not isinstance(head, (bytes, bytearray)):
            return None
        m = re.search(r"RFC822\.SIZE (\d+)",
                      bytes(head).decode("ascii", "replace"))
        return int(m.group(1)) if m else None
    except Exception as e:  # noqa: BLE001 — размер не критичен
        log.debug("mail: UID %s RFC822.SIZE: %s", uid, e)
        return None


def _mark_seen(conn: imaplib.IMAP4, uid: int) -> None:
    typ, data = conn.uid("STORE", str(uid), "+FLAGS", "(\\Seen)")
    if typ != "OK":
        log.warning("mail: UID %s not marked as read: %s %r",
                    uid, typ, data)


# ------------------------------------------------------------------ mime

def _strip_html(text: str) -> str:
    # href-ссылки вытаскиваем ДО удаления тегов: иначе <a href="..."> убивал
    # саму ссылку, и Zoom-приглашение из HTML-письма не находилось
    links = _HTML_HREF_RE.findall(text)
    text = _HTML_BLOCK_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    return html.unescape(" ".join(links + [text]))


def _find_zoom_link(text: str) -> str | None:
    for match in _ZOOM_URL_RE.finditer(text or ""):
        candidate = match.group(0).rstrip(").,;!?")
        if not candidate.lower().startswith(("http://", "https://")):
            candidate = "https://" + candidate
        if link_valid(candidate):
            return candidate
    return None


def _decode_part(part) -> str:
    """Тело MIME-части в текст; неизвестная кодировка — fallback utf-8.

    Реальные письма бывает charset=unknown-8bit (старый Exchange):
    payload.decode падал LookupError, и письмо терялось целиком.
    """
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        log.warning("mail: unknown charset %r, reading as utf-8", charset)
        return payload.decode("utf-8", errors="replace")


def parse_email(raw: bytes) -> dict:
    """Письмо -> {from, subject, message_id, events, errors, fallback_link}.

    ICS-части (text/calendar, application/ics, *.ics) парсятся `parse_ics`;
    ссылка из тела письма — fallback для календарей, где нет URL/описания.
    """
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    calendars: list[str] = []
    seen: set[str] = set()
    body: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        filename = (part.get_filename() or "").lower()
        payload = part.get_payload(decode=True) or b""
        if not payload:
            continue
        if ctype in ("text/calendar", "application/ics") \
                or filename.endswith(".ics"):
            text = _decode_part(part)
            key = hashlib.sha1(
                text.encode("utf-8", "replace")).hexdigest()
            if key not in seen:
                seen.add(key)
                calendars.append(text)
        elif ctype in ("text/plain", "text/html"):
            text = _decode_part(part)
            body.append(_strip_html(text) if ctype == "text/html" else text)
    fallback = _find_zoom_link("\n".join(body))
    events: list[dict] = []
    errors: list[str] = []
    for text in calendars:
        try:
            events.extend(parse_ics(text, require_link=False,
                                    fallback_link=fallback))
        except Exception as e:  # noqa: BLE001 — битый ICS не роняет письмо
            errors.append(f"{type(e).__name__}: {e}")
    return {
        "from": str(msg.get("From", "") or ""),
        "subject": str(msg.get("Subject", "") or ""),
        "message_id": str(msg.get("Message-ID", "") or "").strip(),
        "digest": hashlib.sha1(raw).hexdigest(),
        "events": events,
        "errors": errors,
        "fallback_link": fallback,
    }


# ------------------------------------------------------------------ import

def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def _same_dt(a: dt.datetime | None, b: dt.datetime | None,
             tolerance_s: float = 1.0) -> bool:
    a, b = _as_utc(a), _as_utc(b)
    if a is None or b is None:
        return a is b
    return abs((a - b).total_seconds()) <= tolerance_s


def _header_address(from_header: str) -> str | None:
    """Единственный адрес из заголовка From (display-name отбрасывается)."""
    try:
        pairs = email.utils.getaddresses([from_header or ""])
    except Exception:  # noqa: BLE001 — битый заголовок не должен принимать почту
        return None
    addrs = [addr.strip().lower() for _, addr in pairs if addr and addr.strip()]
    if len(addrs) != 1:
        return None
    addr = addrs[0]
    return addr if _ADDR_RE.match(addr) else None


def _sender_allowed(cfg: MailConfig, from_header: str) -> bool:
    """Allowlist: пустой список — не доверять никому (fail closed)."""
    if not cfg.senders:
        return False
    addr = _header_address(from_header)
    if addr is None:
        return False
    _, _, domain = addr.rpartition("@")
    for sender in cfg.senders:
        if sender.startswith("@"):
            # Домен: только он сам или его поддомены, а не подстрока.
            base = sender[1:]
            if domain == base or domain.endswith("." + base):
                return True
        elif addr == sender:
            return True
    return False


def _resolve_room(room: str) -> tuple[str, str | None] | None:
    room = (room or "").strip()
    if not room:
        return None
    try:
        from .planer_sync import preset_join_for_room
        return preset_join_for_room(room)
    except Exception as e:  # noqa: BLE001 — карта комнат не должна ронять опрос
        log.warning("mail: room %r not allowed: %s", room, e)
        return None


def _synthetic_uid(mail: dict, ev: dict, start: dt.datetime) -> str:
    base = "|".join((mail.get("message_id") or mail.get("digest") or "",
                     ev.get("topic") or "", ev.get("location") or "",
                     start.isoformat()))
    return "mailmsg:" + hashlib.sha1(base.encode("utf-8")).hexdigest()[:40]


def _meeting_arg(link: str | None, mid: str | None) -> str | None:
    """Аргумент meeting_link для create/update_job.

    Полная ссылка приоритетна; голый meeting_id годится, только если это
    цифры (PMN-идентификатор "my/name" без URL не нормализуется).
    """
    if link:
        return link
    if mid and not mid.startswith("my/"):
        return mid
    return None


def _find_by_uid(uid: str) -> Job | None:
    if not uid:
        return None
    with get_session() as s:
        return s.scalars(select(Job).where(Job.ics_uid == uid).limit(1)).first()


def _add_event(job_id: int, event: str, detail: str) -> None:
    try:
        with get_session() as s:
            s.add(SessionEvent(
                job_id=job_id, event=event,
                detail=clip_str(detail, EVENT_DETAIL_MAX,
                                field="session_event.detail")))
            s.commit()
    except Exception as e:  # noqa: BLE001 — журнал не должен ронять импорт
        log.warning("mail: failed to record event %s for #%s: %s",
                    event, job_id, e)


def _same_event(job: Job, *, topic: str, start: dt.datetime | None,
                end: dt.datetime | None, link: str | None,
                mid: str | None, pwd: str | None) -> bool:
    if topic and (job.topic or "").strip() != topic:
        return False
    if not _same_dt(job.start_at, start):
        return False
    if end is not None and not _same_dt(job.end_at, end):
        return False
    if link:
        try:
            wanted = normalize_join_link(link)
        except ValueError:
            wanted = link.strip()
        if job.join_link:
            try:
                stored = normalize_join_link(job.join_link)
            except ValueError:
                stored = (job.join_link or "").strip()
            if stored != wanted:
                return False
        elif mid and job.zoom_meeting_id != mid:
            return False
    elif mid and job.zoom_meeting_id != mid:
        return False
    if pwd and (get_pwd(job.pwd_ref) or None) != pwd:
        return False
    return True


def _event_topic(mail: dict, ev: dict) -> str:
    topic = (ev.get("topic") or "").strip()
    if not topic:
        topic = (mail.get("subject") or "").strip()
    return topic[:512]


def _reschedule_running_job(job: Job, *, mail: dict, old_status: str,
                            dedup_uid: str, topic: str,
                            start: dt.datetime, end: dt.datetime | None,
                            meeting_arg: str, pwd: str | None,
                            attendees: list | None = None
                            ) -> tuple[str, str]:
    """Перенести уже идущую встречу: остановить запись и пересоздать на новое время.

    Старая встреча отменяется через cancel_job (recording/launching получают
    stop-команду), её ics_uid освобождается, и создаётся новая встреча с тем
    же UID — поэтому последующие письма серии (перенос/отмена) снова находят
    актуальную встречу, а не отменённую. Письмо без ATTENDEE (attendees=None)
    переносит сохранённый список старой встречи, а не теряет его.
    """
    old_id = job.id
    old_topic = job.topic
    old_pwd = get_pwd(job.pwd_ref) or None
    old_duration = job.duration_max_min
    if attendees is None:
        attendees = job.attendees_json
    with get_session() as s:
        old = s.get(Job, old_id)
        if old is not None:
            old.ics_uid = None
            s.commit()

    def restore_uid() -> None:
        # UID уже отдан старой встрече: при любом сбое дальше возвращаем
        # его на место — иначе серия писем потеряет якорь (дубль/потеря).
        with get_session() as s:
            old = s.get(Job, old_id)
            if old is not None and old.ics_uid is None:
                old.ics_uid = dedup_uid
                s.commit()

    try:
        cancelled = cancel_job(old_id)
    except Exception:
        restore_uid()
        raise
    if cancelled is None or cancelled.status != "cancelled":
        # Гонка со сменой статуса: не потеряли UID — возвращаем его старой
        # встрече, если новая ещё не создана.
        restore_uid()
        status = "?" if cancelled is None else cancelled.status
        _add_event(old_id, "mail_update_ignored",
                   f"статус {status}; письмо: {mail.get('subject', '')}")
        return "skipped", f"#{old_id} в статусе {status}"
    try:
        created = create_job(meeting_link=meeting_arg, pwd=pwd or old_pwd,
                             topic=topic or old_topic, start_at=start,
                             end_at=end, duration_max_min=old_duration,
                             created_by=MAIL_CREATED_BY, ics_uid=dedup_uid,
                             attendees=attendees)
    except Exception:
        # cancel уже прошёл: вернуть UID, чтобы следующее письмо серии
        # нашло старую встречу и путь самовосстановился (см. audit 12.2026)
        restore_uid()
        raise
    # событие пишем только после успешного создания: при сбое create_job
    # переноса не было (аудит 12.2026)
    _add_event(old_id, "mail_rescheduled",
               f"перенос встречи в статусе {old_status}: запись остановлена; "
               f"письмо: {mail.get('subject', '')}")
    _add_event(created.id, "mail_imported",
               f"письмо: {mail.get('subject', '')}")
    _add_event(created.id, "mail_rescheduled",
               f"перенос с #{old_id} (статус {old_status}); письмо: "
               f"{mail.get('subject', '')}")
    return "updated", f"#{old_id} -> #{created.id}"


def _find_manual_match(*, topic: str, start: dt.datetime,
                       end: dt.datetime | None, link: str | None,
                       mid: str | None) -> Job | None:
    """Ручная scheduled-встреча, совпадающая с событием письма.

    Нужна, чтобы перенос/повторное приглашение не создавало дубль рядом с
    встречей, которую оператор уже завёл вручную (web-UI или API).
    """
    with get_session() as s:
        candidates = list(s.scalars(select(Job).where(
            Job.status == "scheduled",
            Job.ics_uid.is_(None),
            Job.created_by.notin_(INTEGRATION_CREATED_BY),
            Job.source == "zoom",
        ).order_by(Job.id)).all())
    for job in candidates:
        if _same_event(job, topic=topic, start=start, end=end,
                       link=link, mid=mid, pwd=None):
            return job
    return None


def _adopt_manual_job(job: Job, *, mail: dict, dedup_uid: str,
                      topic: str, start: dt.datetime,
                      end: dt.datetime | None, meeting_arg: str,
                      pwd: str | None,
                      attendees: list | None = None,
                      old_job_id: int | None = None) -> tuple[str, str]:
    """Привязать ручную scheduled-встречу к почтовому UID и владению mail."""
    old_creator = job.created_by
    target_topic = topic or job.topic or f"Meeting {job.zoom_meeting_id or job.id}"
    try:
        update_job(job.id, topic=target_topic, meeting_link=meeting_arg,
                   pwd=pwd or "", start_at=start,
                   end_at=end if end is not None else _KEEP,
                   attendees=attendees)
    except (KeyError, ValueError):
        return "skipped", f"#{job.id} уже нельзя изменить"
    with get_session() as s:
        current = s.get(Job, job.id)
        if current is None or current.status != "scheduled":
            return "skipped", f"#{job.id} изменилась во время привязки"
        if current.ics_uid not in (None, dedup_uid):
            return "skipped", f"#{job.id} уже привязана к {current.ics_uid}"
        current.ics_uid = dedup_uid
        current.created_by = MAIL_CREATED_BY
        s.commit()
    detail = (f"письмо: {mail.get('subject', '')}; ручная встреча "
              f"({old_creator}) привязана к UID")
    if old_job_id is not None:
        _add_event(job.id, "mail_rescheduled", f"перенос с #{old_job_id}; "
                                                f"{detail}")
    else:
        _add_event(job.id, "mail_updated", detail)
    return "updated", f"#{job.id}"


def _reschedule_detached_job(job: Job, *, mail: dict, old_status: str,
                             dedup_uid: str, topic: str,
                             start: dt.datetime, end: dt.datetime | None,
                             link: str | None, mid: str | None,
                             meeting_arg: str, pwd: str | None,
                             attendees: list | None = None
                             ) -> tuple[str, str]:
    """Перенести завершённую старую встречу на новое время.

    Старая встреча не отменяется (её запись/протокол уже готовы или
    обработка завершилась ошибкой/отменой), но освобождает UID. Дальше
    привязываемся к совпавшей ручной встрече либо создаём новую. Письмо без
    ATTENDEE (attendees=None) переносит сохранённый список, а не теряет его.
    """
    old_id = job.id
    old_mid = job.zoom_meeting_id
    old_pwd = get_pwd(job.pwd_ref) or None
    old_duration = job.duration_max_min
    if attendees is None:
        attendees = job.attendees_json
    with get_session() as s:
        old = s.get(Job, old_id)
        if old is not None:
            old.ics_uid = None
            s.commit()

    def restore_uid() -> None:
        with get_session() as s:
            old = s.get(Job, old_id)
            if old is not None and old.ics_uid is None:
                old.ics_uid = dedup_uid
                s.commit()

    keep_pwd = pwd or (old_pwd if old_mid and mid and old_mid == mid else None)
    try:
        manual = _find_manual_match(topic=topic, start=start, end=end,
                                    link=link, mid=mid)
        if manual is not None:
            adopted = _adopt_manual_job(
                manual, mail=mail, dedup_uid=dedup_uid, topic=topic,
                start=start, end=end, meeting_arg=meeting_arg, pwd=keep_pwd,
                attendees=attendees, old_job_id=old_id)
            if adopted[0] == "updated":
                _add_event(old_id, "mail_rescheduled",
                           f"перенос встречи в статусе {old_status}: "
                           f"привязана ручная встреча #{manual.id}; письмо: "
                           f"{mail.get('subject', '')}")
                return adopted
        created = create_job(meeting_link=meeting_arg, pwd=keep_pwd,
                             topic=topic, start_at=start, end_at=end,
                             duration_max_min=old_duration,
                             created_by=MAIL_CREATED_BY, ics_uid=dedup_uid,
                             attendees=attendees)
    except Exception:
        restore_uid()
        raise
    _add_event(old_id, "mail_rescheduled",
               f"перенос встречи в статусе {old_status}: создана новая встреча; "
               f"письмо: {mail.get('subject', '')}")
    _add_event(created.id, "mail_imported",
               f"письмо: {mail.get('subject', '')}")
    _add_event(created.id, "mail_rescheduled",
               f"перенос с #{old_id} (статус {old_status}); письмо: "
               f"{mail.get('subject', '')}")
    return "updated", f"#{old_id} -> #{created.id}"


def _apply_event(cfg: MailConfig, mail: dict, ev: dict) -> tuple[str, str]:
    """Создать/обновить/отменить одну VEVENT. Возвращает (outcome, detail).

    outcome: imported | updated | cancelled | skipped. Исключения пробрасываются
    наверх (счётчик errors).
    """
    method = (ev.get("method") or "REQUEST").upper()
    uid = (ev.get("uid") or "").strip()
    link = (ev.get("link") or "").strip() or None
    mid = (ev.get("meeting_id") or "").strip() or None
    pwd = ev.get("pwd")
    location = (ev.get("location") or "").strip()
    # Санитизация сразу и один раз: сравнение «изменились ли участники»
    # обязано работать с той же формой, что сохранена (_clean_attendees
    # идемпотентна). None — письмо без ATTENDEE: об участниках нет данных.
    attendees = _clean_attendees(ev.get("attendees")) or None

    if method not in ("REQUEST", "CANCEL", "PUBLISH", ""):
        # REPLY — ответ участника (PARTSTAT), а не приглашение: встречу не
        # создаёт и не меняет
        return "skipped", f"метод {method} не обрабатывается"

    if method == "CANCEL":
        if not uid:
            return "skipped", "CANCEL без UID"
        job = _find_by_uid(uid)
        if job is None:
            return "skipped", "CANCEL: встреча не найдена"
        if job.created_by != MAIL_CREATED_BY:
            return "skipped", (f"CANCEL: UID принадлежит встрече #{job.id} "
                               f"({job.created_by})")
        if job.status == "cancelled":
            return "skipped", f"CANCEL: #{job.id} уже отменена"
        if job.status not in CANCEL_STATUSES:
            return "skipped", f"CANCEL: #{job.id} в статусе {job.status}"
        cancelled = cancel_job(job.id)
        if cancelled is None:
            return "skipped", f"CANCEL: #{job.id} исчезла"
        _add_event(job.id, "mail_cancelled",
                   f"письмо: {mail.get('subject', '')}")
        return "cancelled", f"#{job.id}"

    # REQUEST: комната из LOCATION -> пресет planer_rooms.json. Если в ICS нет
    # ссылки — берём её из пресета; если ссылка есть, но без пароля (так шлёт
    # portal.example.ru) — пароль/ссылку берём из пресета, иначе бот попадает
    # на экран ввода кода и не входит.
    room_join = _resolve_room(location) if location else None
    if not mid:
        if room_join is None:
            return "skipped", ("нет Zoom-ссылки и комната не сопоставлена "
                               "пресету")
        link, pwd = room_join
        try:
            mid, extracted_pwd = extract_meeting_id(link)
        except ValueError as e:
            return "skipped", f"пресет комнаты: {e}"
        pwd = pwd or extracted_pwd
    elif room_join is not None and not pwd:
        room_link, room_pwd = room_join
        if room_pwd:
            try:
                preset_mid, preset_pwd = extract_meeting_id(room_link)
            except ValueError:
                preset_mid, preset_pwd = None, None
            if preset_mid and preset_mid == mid:
                # Ссылка пресета ведёт на ту же встречу — достаточно пароля.
                pwd = room_pwd or preset_pwd
            else:
                # Заранее подготовленная ссылка: её пароль гарантированно
                # относится к этой встрече (PMN /my/... резолвится в тот же
                # номер, что и URL портала).
                link, pwd = room_link, room_pwd or preset_pwd
                mid = preset_mid or mid

    if not pwd and mid:
        # Комната не сопоставлена (или у пресета нет пароля): пробуем найти
        # сохранённую встречу по самой ссылке/номеру, в т.ч. PMN /my/<name>
        # резолвим в числовой id. Иначе бот упрётся в экран кода доступа.
        from .preset_match import preset_join_for_meeting
        matched = preset_join_for_meeting(mid, link)
        if matched is not None:
            link, pwd, _title = matched
            try:
                mid = extract_meeting_id(link)[0]
            except ValueError:
                pass

    start = _as_utc(ev.get("start_at"))
    if start is None:
        return "skipped", "нет DTSTART"
    now = dt.datetime.now(dt.timezone.utc)
    if start < now - dt.timedelta(minutes=cfg.past_grace_min):
        return "skipped", "встреча в прошлом"
    end = _as_utc(ev.get("end_at"))
    topic = _event_topic(mail, ev)
    dedup_uid = uid or _synthetic_uid(mail, ev, start)
    job = _find_by_uid(dedup_uid)

    # Фильтры по теме/комнате (как макросы MATCHES/NOT_MATCHES) решают только
    # «импортировать ли встречу» — создание и привязку ручной встречи. Встреча,
    # уже принадлежащая почте (найдена по UID), остаётся управляемой письмом:
    # усиление фильтра не должно молча выключать её из расписания (CANCEL и
    # вовсе вне гейта — см. комментарий над методом CANCEL).
    if job is None:
        allowed, why = _event_allowed(cfg, topic=topic, room=location)
        if not allowed:
            return "skipped", why

    meeting_arg = _meeting_arg(link, mid)
    if meeting_arg is None:
        return "skipped", "нет пригодной Zoom-ссылки"

    if job is not None:
        if job.created_by != MAIL_CREATED_BY:
            return "skipped", (f"UID занят встречей #{job.id} "
                               f"({job.created_by})")
        changed = not _same_event(job, topic=topic, start=start, end=end,
                                  link=link, mid=mid, pwd=pwd)
        if job.status != "scheduled":
            if job.status in RESCHEDULE_RUNNING_STATUSES:
                if not changed:
                    return "skipped", f"#{job.id} без изменений"
                return _reschedule_running_job(
                    job, mail=mail, old_status=job.status, dedup_uid=dedup_uid,
                    topic=topic, start=start, end=end,
                    meeting_arg=meeting_arg, pwd=pwd, attendees=attendees)
            if job.status in RESCHEDULE_DETACH_STATUSES:
                if not changed:
                    return "skipped", f"#{job.id} без изменений"
                return _reschedule_detached_job(
                    job, mail=mail, old_status=job.status, dedup_uid=dedup_uid,
                    topic=topic, start=start, end=end, link=link, mid=mid,
                    meeting_arg=meeting_arg, pwd=pwd, attendees=attendees)
            _add_event(job.id, "mail_update_ignored",
                       f"статус {job.status}; письмо: "
                       f"{mail.get('subject', '')}")
            return "skipped", f"#{job.id} в статусе {job.status}"
        # только смена списка участников — тоже изменение (перезаписываем
        # attendees_json); для идущей/завершённой встречи это не повод
        # останавливать запись, поэтому diff участников учитывается лишь
        # здесь. Письмо без ATTENDEE (attendees=None) — об участниках нет
        # данных: сохранённый список не затираем и «изменением» не считаем
        stored_attendees = _clean_attendees(job.attendees_json) or []
        if not changed and (attendees is None
                            or attendees == stored_attendees):
            return "skipped", f"#{job.id} без изменений"
        update_job(job.id, topic=topic or job.topic,
                   meeting_link=meeting_arg, pwd=pwd or "",
                   start_at=start,
                   end_at=end if end is not None else _KEEP,
                   attendees=attendees)
        _add_event(job.id, "mail_updated",
                   f"письмо: {mail.get('subject', '')}")
        return "updated", f"#{job.id}"

    manual = _find_manual_match(topic=topic, start=start, end=end,
                                link=link, mid=mid)
    if manual is not None:
        return _adopt_manual_job(manual, mail=mail, dedup_uid=dedup_uid,
                                 topic=topic, start=start, end=end,
                                 meeting_arg=meeting_arg, pwd=pwd,
                                 attendees=attendees)
    created = create_job(meeting_link=meeting_arg, pwd=pwd,
                         topic=topic, start_at=start, end_at=end,
                         created_by=MAIL_CREATED_BY, ics_uid=dedup_uid,
                         attendees=attendees)
    _add_event(created.id, "mail_imported",
               f"письмо: {mail.get('subject', '')}")
    return "imported", f"#{created.id}"


def _empty_result() -> dict:
    result = {"ok": True, "configured": True}
    result.update({key: 0 for key in _RESULT_KEYS})
    result.update({"uidvalidity": None, "last_uid": None,
                   "uids_total": 0, "uids_processed": 0})
    return result


def _process_message(cfg: MailConfig, mail: dict, result: dict) -> str:
    """Обработать письмо. Вернуть: "ok" — письмо наше (можно ставить \\Seen
    и двигать last_uid), "skip" — не наше (\\Seen не ставим), "failed" —
    хотя бы одно событие упало с исключением: письмо должно быть повторено,
    \\Seen и last_uid для него НЕ продвигаем (иначе приглашение теряется,
    хотя повторные попытки через UID_MAX_ATTEMPTS предусмотрены)."""
    if not _sender_allowed(cfg, mail.get("from", "")):
        result["skipped"] += 1
        return "skip"
    if mail.get("errors"):
        result["errors"] += len(mail["errors"])
        log.warning("mail: broken ICS in message %r: %s",
                    mail.get("subject"), "; ".join(mail["errors"]))
    events = mail.get("events") or []
    if not events:
        result["skipped"] += 1
        return "ok"
    failed = False
    for ev in events:
        result["events"] += 1
        try:
            outcome, detail = _apply_event(cfg, mail, ev)
        except Exception as e:  # noqa: BLE001 — одно событие не роняет письмо
            result["errors"] += 1
            failed = True
            log.warning("mail: event %r not processed: %s: %s",
                        ev.get("uid") or ev.get("topic"),
                        type(e).__name__, e)
            continue
        if outcome in result:
            result[outcome] += 1
        log.info("mail: %s %s (%s)", outcome, detail,
                 (ev.get("topic") or "")[:80])
    return "failed" if failed else "ok"


def _record_uid_failure(state: dict, uid: int) -> bool:
    """Учсть сбой обработки UID. True — попытки исчерпаны: UID пропускаем
    (last_uid сдвинут, опрос продолжается); False — письмо будет повторено
    (last_uid не трогаем)."""
    fails = state.setdefault("fail_counts", {})
    fails[str(uid)] = int(fails.get(str(uid), 0)) + 1
    if fails[str(uid)] >= UID_MAX_ATTEMPTS:
        # Аудит 12.2026 (H2): раньше break без продвижения last_uid
        # навсегда блокировал опрос на одном «ядовитом» письме. После N
        # попыток пропускаем UID и продолжаем с оставшимися письмами.
        log.error("mail: UID %s not processed %d times — skipped, "
                  "polling continues", uid, fails[str(uid)])
        state["last_uid"] = uid
        fails.pop(str(uid), None)
        return True
    return False


def _poll_locked(cfg: MailConfig) -> dict:
    state = _read_state()
    if state.get("account") != cfg.account_key:
        state = {"account": cfg.account_key}
    result = _empty_result()
    if not cfg.senders:
        log.warning(
            "mail: MAIL_SCAN=1 but MAIL_IMAP_SENDERS is empty — no sender "
            "is trusted, every message will be skipped")
    try:
        with _imap_connection(cfg) as conn:
            uids = _search_uids(conn, cfg, state)
            result["uidvalidity"] = state.get("uid_validity")
            result["uids_total"] = len(uids)
            for uid in uids[:cfg.max_per_poll]:
                result["messages"] += 1
                result["uids_processed"] += 1
                try:
                    size = _fetch_size(conn, uid)
                    if size is not None and size > MAX_MESSAGE_BYTES:
                        result["errors"] += 1
                        log.warning("mail: UID %s exceeds %s MB "
                                    "(RFC822.SIZE %s) — skipped",
                                    uid, MAX_MESSAGE_BYTES // (1024 * 1024),
                                    size)
                        state["last_uid"] = uid
                        continue
                    raw = _fetch_raw(conn, uid)
                    if raw is None:
                        result["errors"] += 1
                        state["last_uid"] = uid
                        continue
                    if len(raw) > MAX_MESSAGE_BYTES:
                        result["errors"] += 1
                        log.warning("mail: UID %s exceeds %s MB — skipped",
                                    uid, MAX_MESSAGE_BYTES // (1024 * 1024))
                        state["last_uid"] = uid
                        continue
                    mail = parse_email(raw)
                    outcome = _process_message(cfg, mail, result)
                    if outcome == "failed":
                        # Аудит 12.2026: частичный сбой события — не успешная
                        # обработка: last_uid и \Seen не двигаем, письмо
                        # повторяется (fail_counts/UID_MAX_ATTEMPTS).
                        if _record_uid_failure(state, uid):
                            continue
                        break
                    if cfg.mark_seen and outcome != "skip":
                        try:
                            _mark_seen(conn, uid)
                        except Exception as e:  # noqa: BLE001 — флаг не критичен
                            log.warning("mail: UID %s STORE: %s", uid, e)
                    # Только после успешной обработки: транзиентная ошибка
                    # (БД/сеть) не должна «съесть» приглашение навсегда.
                    state["last_uid"] = uid
                    state.get("fail_counts", {}).pop(str(uid), None)
                except Exception as e:  # noqa: BLE001 — письмо важнее остальных
                    result["errors"] += 1
                    log.warning("mail: UID %s not processed: %s: %s",
                                uid, type(e).__name__, e)
                    if _record_uid_failure(state, uid):
                        continue
                    break  # last_uid не двигаем — повторим это письмо
    except Exception as e:  # noqa: BLE001 — сеть/логин/папка
        result["ok"] = False
        result["error"] = f"{type(e).__name__}: {e}"[:500]
        log.warning("mail: poll failed: %s", result["error"])
    result["ok"] = bool(result.get("ok")) and result["errors"] == 0
    result["last_uid"] = state.get("last_uid")
    state.update({
        "last_check_ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "last_ok": result["ok"],
        "last_error": result.get("error"),
        "last_result": result,
    })
    _write_state(state)
    return result


def poll_once(*, force: bool = False) -> dict:
    """Один опрос ящика. force=True — игнорировать MAIL_POLL_MIN (кнопка/API)."""
    cfg = load_config()
    if not cfg.enabled:
        return {"ok": False, "configured": False,
                "error": "интеграция выключена: MAIL_SCAN=0 или не задан "
                         "MAIL_IMAP_HOST/SMTP_HOST"}
    global _last_poll_monotonic
    now = time.monotonic()
    if not force and _last_poll_monotonic \
            and (now - _last_poll_monotonic) < cfg.poll_min * 60:
        return {"ok": True, "configured": True, "skipped": 1,
                "detail": "интервал опроса ещё не истёк"}
    if not _poll_lock.acquire(blocking=False):
        return {"ok": False, "configured": True, "busy": True,
                "error": "проверка уже выполняется"}
    try:
        _last_poll_monotonic = time.monotonic()
        return _poll_locked(cfg)
    finally:
        _poll_lock.release()


def test_connection() -> dict:
    """Проверить логин/папку без чтения писем (для страницы и REST)."""
    cfg = load_config()
    if not cfg.enabled:
        return {"ok": False, "configured": False,
                "detail": "интеграция выключена: MAIL_SCAN=0 или не задан "
                          "MAIL_IMAP_HOST/SMTP_HOST"}
    try:
        with _imap_connection(cfg):
            pass
    except Exception as e:  # noqa: BLE001 — диагностика, а не падение
        detail = f"{type(e).__name__}: {e}"[:500]
        _record_test(False, detail)
        return {"ok": False, "configured": True, "detail": detail}
    detail = (f"IMAP {cfg.host}:{cfg.port} ({cfg.security}), "
              f"ящик {cfg.mailbox}: OK")
    _record_test(True, detail)
    return {"ok": True, "configured": True, "detail": detail}


def recent_jobs(limit: int = 20) -> list[Job]:
    """Последние встречи, созданные почтовой интеграцией (для страницы)."""
    try:
        with get_session() as s:
            return list(s.scalars(
                select(Job).where(Job.created_by == MAIL_CREATED_BY)
                .order_by(Job.id.desc()).limit(limit)).all())
    except Exception as e:  # noqa: BLE001 — страница не должна падать
        log.warning("mail: failed to read meetings: %s", e)
        return []
