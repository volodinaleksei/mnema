"""Подбор сохранённого пресета Zoom по самой встрече.

Почтовый/портальный URL часто приходит без пароля (например,
``https://us06web.zoom.us/j/9662572906``), а пресет хранит PMN-ссылку с
паролем (``https://us06web.zoom.us/my/corp.vip``). Числовой id и PMN-имя не
сравниваются напрямую, поэтому PMN-ссылку резолвим через редирект Zoom
``/my/<name> -> /j/<id>`` (с кэшем) и сопоставляем уже числовые id.

Используется в ``join-info`` и при импорте письма: если у job нет пароля,
бот получает подготовленную ссылку пресета вместе с её паролем и не
упирается в экран кода доступа.
"""
from __future__ import annotations

import logging
import re
import time

import httpx

from .presets_api import get_preset_join, list_presets
from .zoom_link import extract_meeting_id, normalize_join_link

log = logging.getLogger("mnema.preset_match")

_NUMERIC_ID = re.compile(r"^\d{9,11}$")
_JOIN_PATH = re.compile(r"/j/(\d{9,11})")
_PMN_OK_TTL_S = 24 * 3600      # удачное соответствие PMN -> id меняется редко
_PMN_MISS_TTL_S = 300          # неудачу не кэшируем надолго (Zoom мог быть недоступен)
_PMN_TIMEOUT_S = 3.0
_PMN_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120 Safari/537.36")

# pmn_link -> (expires_ts, numeric_id | None)
_pmn_cache: dict[str, tuple[float, str | None]] = {}


def clear_cache() -> None:
    """Сбросить кэш PMN-резолва (тесты/смена настроек)."""
    _pmn_cache.clear()


def _is_pmn(mid: str | None) -> bool:
    return bool(mid) and mid.startswith("my/")


def resolve_pmn_meeting_id(pmn_link: str, *,
                           timeout: float = _PMN_TIMEOUT_S) -> str | None:
    """Числовой meeting id для PMN-ссылки ``/my/<name>`` (через редирект Zoom)."""
    now = time.time()
    hit = _pmn_cache.get(pmn_link)
    if hit is not None and hit[0] > now:
        return hit[1]
    nid = _fetch_pmn_id(pmn_link, timeout)
    _pmn_cache[pmn_link] = (
        now + (_PMN_OK_TTL_S if nid else _PMN_MISS_TTL_S), nid)
    return nid


def _fetch_pmn_id(pmn_link: str, timeout: float) -> str | None:
    try:
        r = httpx.get(pmn_link, follow_redirects=False, timeout=timeout,
                      headers={"User-Agent": _PMN_UA})
    except httpx.HTTPError as e:
        log.warning("preset match: PMN resolve %s failed: %s", pmn_link, e)
        return None
    loc = r.headers.get("location") or ""
    m = _JOIN_PATH.search(loc)
    if m:
        return m.group(1)
    # Не все клиенты получают 302: в теле страницы тоже бывает /j/<id>.
    try:
        m = _JOIN_PATH.search(r.text or "")
    except Exception:  # noqa: BLE001 — тело может быть не текстом
        m = None
    return m.group(1) if m else None


def preset_join_for_meeting(meeting_id: str | None,
                            join_link: str | None = None
                            ) -> tuple[str, str | None, str] | None:
    """(meeting_link, pwd, title) сохранённого пресета для этой встречи.

    Порядок: точное совпадение ссылки, затем точное совпадение meeting_id,
    затем числовой id, вытащенный из PMN-ссылки пресета. Нет совпадения —
    None. Не меняет job, только читает пресеты/secrets store.
    """
    job_mid = (meeting_id or "").strip() or None
    norm_job = None
    if join_link:
        try:
            norm_job = normalize_join_link(join_link)
        except ValueError:
            norm_job = None

    entries: list[tuple[str, str, str | None, str | None, str | None]] = []
    for preset in list_presets():
        got = get_preset_join(preset.id)
        if not got or not got[0]:
            continue
        link, pwd = got
        try:
            mid, _ = extract_meeting_id(link)
        except ValueError:
            mid = None
        try:
            norm = normalize_join_link(link)
        except ValueError:
            norm = None
        entries.append((preset.title, link, pwd, mid, norm))

    if norm_job:
        for title, link, pwd, _mid, norm in entries:
            if norm and norm == norm_job:
                return link, pwd, title

    if job_mid:
        for title, link, pwd, mid, _norm in entries:
            if mid and mid == job_mid:
                return link, pwd, title

    if job_mid and _NUMERIC_ID.match(job_mid):
        for title, link, pwd, mid, _norm in entries:
            if _is_pmn(mid) and resolve_pmn_meeting_id(link) == job_mid:
                return link, pwd, title

    return None
