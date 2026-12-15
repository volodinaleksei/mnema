"""Нормализация ссылок-приглашений Zoom (FT-1) + структурные причины сбоя (FT-5)."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

# FT-5: структурные причины, которые НЕ ретраятся
STRUCTURAL_FAIL_REASONS = frozenset({
    "zoom_requires_rtms", "auth_session_missing", "waiting_room_stuck",
})

ALL_FAIL_REASONS = STRUCTURAL_FAIL_REASONS | frozenset({
    "not_started", "page_crash", "timeout", "wrong_password",
    "llm_screen_mismatch",
})

_RE_DIRECT = re.compile(r"app\.zoom\.us/wc/(\d+)")
_RE_INVITE = re.compile(r"zoom\.us/j/(\d+)")
_RE_PMN = re.compile(r"zoom\.us/my/([\w.\-]+)")


def _zoom_host_ok(u) -> bool:
    """Хоть только zoom.us (или его поддомен) по http(s). Без этой проверки
    регексы находили 'zoom.us/j/<цифры>' в любом месте строки: ссылка на
    чужой host (в т.ч. file:// или внутренний адрес) проходила валидацию,
    и web-bot открывал её браузером с залогиненной Zoom-сессией."""
    if u.scheme not in ("http", "https"):
        return False
    host = (u.hostname or "").lower()
    return host == "zoom.us" or host.endswith(".zoom.us")


def extract_meeting_id(link_or_id: str) -> tuple[str, str | None]:
    """Возвращает (meeting_id, pwd) из ссылки-приглашения или сырого id.

    Для PMN-ссылок (zoom.us/my/<name>) meeting_id = 'my/<name>'.
    """
    s = link_or_id.strip()
    if re.fullmatch(r"\d{9,11}", s):
        return s, None
    full = s if "://" in s else "https://" + s
    u = urlparse(full)
    if not _zoom_host_ok(u):
        raise ValueError("Ссылка должна вести на zoom.us")
    m = _RE_INVITE.search(full) or _RE_DIRECT.search(full)
    if m:
        mid = m.group(1)
    else:
        mp = _RE_PMN.search(full)
        if not mp:
            raise ValueError("Не распознан формат ссылки Zoom")
        mid = "my/" + mp.group(1)
    pwd = parse_qs(u.query).get("pwd") or parse_qs(u.query).get("passcode")
    return mid, (pwd[0] if pwd else None)


def link_valid(candidate: str) -> bool:
    """True если строчка - корректная ссылка Zoom или сырой ID встречи."""
    try:
        extract_meeting_id(candidate or "")
        return True
    except ValueError:
        return False


def normalize_join_link(link: str) -> str:
    """Ссылка без пароля для хранения (pwd - в secrets store).

    Ссылка без схемы (us04web.zoom.us/j/...) нормализуется в https-URL;
    чистый номер встречи остаётся как есть (у него нет query)."""
    if not link:
        return link
    s = link.strip()
    if not s:
        return s
    if re.fullmatch(r"\d{9,11}", s):
        return s
    full = s if "://" in s else "https://" + s
    u = urlparse(full)
    if not _zoom_host_ok(u):
        raise ValueError("Ссылка должна вести на zoom.us")
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
         if k not in ("pwd", "passcode")]
    return u._replace(query=urlencode(q)).geturl()


def join_url_template(template: str, meeting_id: str, pwd: str | None) -> str:
    url = template.replace("{meeting_id}", meeting_id)
    if pwd:
        url = url.replace("{pwd}", pwd)
    else:
        url = url.replace("{pwd}", "").replace("?pwd=", "").replace("&pwd=", "")
    return url
