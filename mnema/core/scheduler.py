"""Local'noye raskhanie vstrech (FT-3a) na APScheduler + import .ics.

Planirovshchik — tread' vnutri protsessa api (6.4). Postanovka Job:
za BOT_PREJOIN_SECONDS do start_at. Bez Zoom API.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from .db import get_session
from .models import Job, SessionEvent
from .notify import NotifyService
from .zoom_link import extract_meeting_id

log = logging.getLogger("mnema.scheduler")


def parse_ics(text: str, *, require_link: bool = True,
              fallback_link: str | None = None) -> list[dict]:
    """Минимальный parser VEVENT (DTSTART/DTEND/SUMMARY/DESCRIPTION/LOCATION/URL/UID).

    Возвращает [{meeting_id, pwd, topic, start_at, end_at, duration_max_min,
    uid, method, link, location}].
    require_link=False — не отбрасывать события без Zoom-ссылки (нужно
    почтовой интеграции: CANCEL приходит без ссылки, а REQUEST может
    разрешиться через LOCATION -> пресет). fallback_link — ссылка из тела
    письма, если в самом ICS её нет.
    """
    from icalendar import Calendar
    from .zoom_link import link_valid
    events = []
    cal = Calendar.from_ical(text)
    method = (str(cal.get("METHOD", "") or "").upper() or "REQUEST")
    for comp in cal.walk("VEVENT"):
        summary = str(comp.get("SUMMARY", "") or "")
        desc = str(comp.get("DESCRIPTION", "") or "")
        loc = str(comp.get("LOCATION", "") or "")
        uid = str(comp.get("UID", "") or "")
        url = str(comp.get("URL", "") or "").strip()
        status = str(comp.get("STATUS", "") or "").upper()
        ev_method = "CANCEL" if status == "CANCELLED" else method
        start = comp.get("DTSTART")
        if start is None and not (not require_link and ev_method == "CANCEL"):
            # CANCEL без DTSTART — валидное отменяющее письмо; остальным
            # событиям без времени делать нечего (import_ics и раньше их
            # пропускал).
            continue
        start_dt = None
        if start is not None:
            start_dt = start.dt
            # all-day VEVENT: DTSTART/DTEND — datetime.date (не datetime), нет
            # .tzinfo → AttributeError, который гулял выше и событие тихо
            # пропускалось. Трактуем как полночь локального времени.
            if not isinstance(start_dt, dt.datetime):
                start_dt = dt.datetime(start_dt.year, start_dt.month, start_dt.day)
            if start_dt.tzinfo is None:
                from .tz import local_to_utc
                start_dt = local_to_utc(start_dt)
        end = comp.get("DTEND")
        end_dt = None
        dur_min = None
        if end is not None:
            end_dt = end.dt
            if not isinstance(end_dt, dt.datetime):
                end_dt = dt.datetime(end_dt.year, end_dt.month, end_dt.day)
            if end_dt.tzinfo is None:
                # floating time (RFC 5545): наивные DTSTART/DTEND — оба
                # локальное время; трактовать DTEND как UTC сдвигало
                # длительность на +3ч (14:00-15:00 -> 4 часа)
                from .tz import local_to_utc
                end_dt = local_to_utc(end_dt)
            if start_dt is not None:
                dur_min = int((end_dt - start_dt).total_seconds() // 60)
        link_src = f"{desc} {loc} {summary} {url}"
        if fallback_link:
            link_src += f" {fallback_link}"
        # URL — штатное место Zoom-ссылки в приглашениях портала
        # (portal.example.ru), DESCRIPTION/LOCATION — у внешних календарей.
        link = None
        if url and link_valid(url):
            link = url
        else:
            murl = re.search(r"https?://[^\s<>\"']*zoom\.us/[^\s<>\"']+",
                             link_src, re.I)
            if murl:
                cand = murl.group(0).rstrip(").,;!?")
                if link_valid(cand):
                    link = cand
        mid = pwd = None
        m = re.search(r"zoom\.us/[jp]/(\d+)", link_src)
        if m:
            mid = m.group(1)
        else:
            m = re.search(r"/wc/(\d+)", link_src)
            if m:
                mid = m.group(1)
            else:
                m = re.search(r"zoom\.us/my/([\w.\-]+)", link_src)
                if m:
                    mid = "my/" + m.group(1)
        p = re.search(r"[?&](?:pwd|passcode)=([\w-]+)", link_src)
        if p:
            pwd = p.group(1)
        events.append({"meeting_id": mid, "pwd": pwd, "topic": summary,
                       "start_at": start_dt, "end_at": end_dt,
                       "duration_max_min": dur_min, "uid": uid,
                       "method": ev_method, "link": link, "location": loc})
    if require_link:
        return [e for e in events
                if e["meeting_id"] and e["start_at"] is not None]
    return events


def schedule_job_for(job_id: int) -> None:
    """Postavit' v ochered' zapuska: za BOT_PREJOIN do start_at (ili srazu)."""
    from . import jobs_launch  # lok. import dlya uniklanija cikla
    with get_session() as s:
        job = s.get(Job, job_id)
        start_at = job.start_at
    prejoin = int(os.environ.get("BOT_PREJOIN_SECONDS", "300") or 300)
    nowts = dt.datetime.now(dt.timezone.utc)
    if start_at is None:
        run_at = nowts
    else:
        if start_at.tzinfo is None:
            # SQLite вернёт start_at наивным: записан он всегда aware UTC
            # (web/API переводят локальный ввод в UTC до записи), значит
            # наивное значение из БД — это UTC, а НЕ локальное время.
            # Повторный local_to_utc сдвигал запуск на -3ч (vstrecha 56/57).
            start_at = start_at.replace(tzinfo=dt.timezone.utc)
        run_at = max(start_at - dt.timedelta(seconds=prejoin), nowts)
    jobs_launch.enqueue_launch(job_id, run_at)


def reschedule_missed_jobs() -> int:
    """Vosstanovlenie posle restarta api: in-memory APScheduler teryaet
    odozhennye zapiski launch:*, rposeskhaem ih zanovo dlya vseh scheduled job.

    Prossrochennye start_at gaydut srazu (schedule_job_for ogranichivaet
    run_at = max(start_at - prejoin, now)): bot zaidyot v idushchuyu vstrechu.
    """
    with get_session() as s:
        ids = [j.id for j in s.execute(
            select(Job).where(Job.status == "scheduled")).scalars()]
    for jid in ids:
        try:
            schedule_job_for(jid)
        except Exception:  # noqa: BLE001 — odna upavshaya job ne lonit rest
            continue
    return len(ids)


_scheduler: BackgroundScheduler | None = None


def get_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is None:
        from .tz import app_tz
        # cron (digest 09:00, health 09:00) — po lokal'nomu poyasu, ne po UTC
        _scheduler = BackgroundScheduler(timezone=app_tz())
    return _scheduler


def start_default_jobs() -> None:
    sch = get_scheduler()
    health = os.environ.get("SESSION_HEALTHCRON", "0 9 * * *").strip()
    if health:
        sch.add_job(session_health_job, CronTrigger.from_crontab(health),
                    id="session_health", replace_existing=True)
    digest = os.environ.get("ALERT_DIGEST_CRON", "0 9 * * *").strip()
    if digest:
        sch.add_job(digest_job, CronTrigger.from_crontab(digest),
                    id="alert_digest", replace_existing=True)
    # ezhechasy: review timeouts + dispatch uedomebleniy
    sch.add_job(maintenance_job, "interval", minutes=5, id="maintenance",
                replace_existing=True)
    # почта: тик раз в минуту, реальный интервал — MAIL_POLL_MIN
    sch.add_job(mail_sync_job, "interval", minutes=1, id="mail_sync",
                replace_existing=True)
    if not sch.running:
        sch.start()


def mail_sync_job() -> None:
    """Опрос почтового ящика (расписание из ICS-приглашений)."""
    try:
        from .mail_sync import poll_once
        result = poll_once()
        if result.get("messages") or result.get("error"):
            log.info("mail poll: ok=%s messages=%s imported=%s updated=%s "
                     "cancelled=%s skipped=%s errors=%s",
                     result.get("ok"), result.get("messages", 0),
                     result.get("imported", 0), result.get("updated", 0),
                     result.get("cancelled", 0), result.get("skipped", 0),
                     result.get("errors", 0))
    except Exception:  # noqa: BLE001 — почта не должна ронять планировщик
        log.exception("mail poll failed")


def session_health_job() -> None:
    """Health-check Zoom-sessii (FT-24): proverka cherez web-bot queue."""
    from . import jobs_launch
    jobs_launch.request_session_healthcheck()


def digest_job() -> None:
    NotifyService().build_digest()


def maintenance_job() -> None:
    from .pipeline import (expire_confirm_end_requests, retention_purge,
                           review_timeout_check, stalled_launching_watch,
                           stalled_processing_watch, stalled_recording_watch)
    from .uploads import gc_stale_uploads
    try:
        review_timeout_check()
    except Exception:  # noqa: BLE001 — odin shag ne dolzhen propuskat' ostal'nyye
        log.exception("review_timeout_check failed")
    try:
        expire_confirm_end_requests()
    except Exception:  # noqa: BLE001 — expiry ne dolzhen lonit' maintenance
        log.exception("expire_confirm_end_requests failed")
    try:
        stalled_launching_watch()
    except Exception:  # noqa: BLE001 — watchdog ne dolzhen lonit' maintenance
        log.exception("stalled_launching_watch failed")
    try:
        stalled_recording_watch()
    except Exception:  # noqa: BLE001 — watchdog ne dolzhen lonit' maintenance
        pass
    try:
        stalled_processing_watch()
    except Exception:  # noqa: BLE001 — P1-1: sweeper ne lonit maintenance
        log.exception("stalled_processing_watch failed")
    try:
        NotifyService().dispatch_pending()
    except Exception:  # noqa: BLE001 — otkaz SMTP/rendera ne lonit ostatok tika
        log.exception("dispatch_pending failed")
    try:
        from .jobs_launch import drain_pending_commands
        drain_pending_commands()
    except Exception:  # noqa: BLE001 — P3-18: fallback-kanal ne lonit maintenance
        log.exception("drain_pending_commands failed")
    try:
        gc_stale_uploads()
    except Exception:  # noqa: BLE001 — GC ne dolzhen lonit' maintenance
        pass
    try:
        retention_purge()
    except Exception:  # noqa: BLE001 — P2-6: retention ne lonit maintenance
        log.exception("retention_purge failed")
    try:
        from .export import retry_pending_exports
        retry_pending_exports()
    except Exception:  # noqa: BLE001 — export ne dolzhen lonit' maintenance
        pass


def import_ics(text: str) -> int:
    """Import VEVENTov v Joby. P3-17: sobytiya s UID, kotoryy uzhe v BDD,
    propuskayutsya (dedup) — poves' odin kalendar dva raza i ne poluchi
    dubley. Bez UID (redkiy generators) — kak ran'she, sozdyaetsya."""
    from .jobs_api import create_job
    from sqlalchemy import select as _select
    from .models import Job
    with get_session() as s:
        known_uids = {u for (u,) in s.execute(
            _select(Job.ics_uid).where(Job.ics_uid.is_not(None)))}
    count = 0
    skipped = 0
    for ev in parse_ics(text):
        uid = (ev.get("uid") or "").strip() or None
        if uid and uid in known_uids:
            skipped += 1
            continue
        try:
            job = create_job(meeting_id=ev["meeting_id"], pwd=ev["pwd"],
                             topic=ev["topic"], start_at=ev["start_at"],
                             duration_max_min=ev["duration_max_min"],
                             created_by="ics", ics_uid=uid)
            if uid:
                known_uids.add(uid)
            count += 1
            del job
        except Exception as e:  # noqa: BLE001 — propuskaem nekorrektnye sobytiya
            log.warning("ics: propushcheno sobytie %r (%s): %s",
                        ev.get("topic"), ev.get("uid"), e)
            continue
    if skipped:
        log.info("ics: propushcheno dubley po UID: %s", skipped)
    return count
