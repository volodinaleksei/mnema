"""Normalizaciya ssylok-priglasheniy Zoom (FT-1) + strukturnye prizey sbota (FT-5)."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

# FT-5: strukturnye prizey, kotorye NE retrayutsya
STRUCTURAL_FAIL_REASONS = frozenset({
    "zoom_requires_rtms", "auth_session_missing", "waiting_room_stuck",
})

ALL_FAIL_REASONS = STRUCTURAL_FAIL_REASONS | frozenset({
    "not_started", "page_crash", "timeout",
})

_RE_DIRECT = re.compile(r"app\.zoom\.us/wc/(\d+)")
_RE_INVITE = re.compile(r"zoom\.us/j/(\d+)")
_RE_PMN = re.compile(r"zoom\.us/my/([\w.\-]+)")


def _zoom_host_ok(u) -> bool:
    """Khoch tol'ko zoom.us (ili ego poddomen) po http(s). Bez etoy proverki
    regexy nahodili 'zoom.us/j/<cifry>' v lyubom meste stroki: ssylka na
    chuzhoy host (v t.ch. file:// ili vnutrenniy adres) prohodila validatsiyu,
    i web-bot otkryval eyo brauzerom s zalognennoy Zoom-sessiey."""
    if u.scheme not in ("http", "https"):
        return False
    host = (u.hostname or "").lower()
    return host == "zoom.us" or host.endswith(".zoom.us")


def extract_meeting_id(link_or_id: str) -> tuple[str, str | None]:
    """Vozvrachaet (meeting_id, pwd) iz ssylki-priglasheniya ili syrogo id.

    Dlya PMN-ssilok (zoom.us/my/<name>) meeting_id = 'my/<name>'.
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
    """True esli strokeka - korektnaya ssylka Zoom ili syroi ID vstrechi."""
    try:
        extract_meeting_id(candidate or "")
        return True
    except ValueError:
        return False


def normalize_join_link(link: str) -> str:
    """Ssylka bez parolya dlya hrineniya (pwd - v secrets store).

    Ssylka bez skhemy (us04web.zoom.us/j/...) normalizuyetsya v https-URL;
    chistyy nomer vstrechi ostayetsya kak est' (u nego net query)."""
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
