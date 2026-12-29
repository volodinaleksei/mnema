"""Локальное расписание встреч на APScheduler + import .ics.

Планировщик — поток внутри процесса api (6.4). Постановка Job:
за BOT_PREJOIN_SECONDS до start_at. Без Zoom API.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from . import settings
from .db import get_session
from .models import Job, SessionEvent
from .notify import NotifyService
from .zoom_link import extract_meeting_id

log = logging.getLogger("mnema.scheduler")


def _parse_attendees(comp) -> list[dict]:
    """ATTENDEE VEVENT'а -> [{"name", "email", "partstat"}, ...] только живых участников.

    CUTYPE=RESOURCE (комнаты-ресурсы: Zoom Vip, Мурманск, admin@) — не
    участники, для будущей рассылки протоколов они бесполезны и только
    замусорили бы список. CUTYPE по RFC отсутствует = INDIVIDUAL. PARTSTAT
    (статус ответа) сохраняется, при отсутствии — NEEDS-ACTION по RFC 5545:
    рассылка протокола отказавшемуся — отдельное решение, но выбор требует
    данных. Дедуп по почте (регистронезависимо), порядок — как в письме.
    """
    out: list[dict] = []
    seen: set[str] = set()
    raw = comp.get("ATTENDEE")
    for att in (raw if isinstance(raw, list) else [raw]):
        if att is None:
            continue
        try:
            params = att.params or {}
            value = str(att)
        except AttributeError:
            continue
        cutype = str(params.get("CUTYPE", "") or "INDIVIDUAL").upper()
        if cutype != "INDIVIDUAL":
            continue
        addr = value.strip()
        if addr.lower().startswith("mailto:"):
            addr = addr[len("mailto:"):].strip()
        addr = addr.lower()
        if not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+", addr):
            continue
        if addr in seen:
            continue
        seen.add(addr)
        name = str(params.get("CN", "") or "").strip()
        partstat = str(params.get("PARTSTAT", "") or "NEEDS-ACTION").strip().upper()
        out.append({"name": name, "email": addr, "partstat": partstat})
    return out


def parse_ics(text: str, *, require_link: bool = True,
              fallback_link: str | None = None) -> list[dict]:
    """Минимальный parser VEVENT (DTSTART/DTEND/SUMMARY/DESCRIPTION/LOCATION/URL/UID/ATTENDEE).

    Возвращает [{meeting_id, pwd, topic, start_at, end_at, duration_max_min,
    uid, method, link, location, attendees}]; attendees —
    [{"name", "email", "partstat"}, ...] только живых участников (CUTYPE=
    RESOURCE — комнаты-ресурсы — пропускаются), дедуп по почте, partstat —
    PARTSTAT (по умолчанию NEEDS-ACTION); пустой список — ATTENDEE не было.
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
        # Пароль — в query (?pwd=/?passcode=) или текстом приглашения
        # ("Passcode: 123456", "Код доступа: 123456"): портал планёрок
        # присылает URL без pwd, а у внешних календарей код часто в описании.
        p = re.search(r"[?&](?:pwd|passcode)=([\w.\-]+)", link_src)
        if not p:
            p = re.search(
                r"(?:passcode|password|pwd|код\s+доступа|пароль)\s*[:=]\s*"
                r"([A-Za-z0-9._\-]+)", link_src, re.I)
        if p:
            pwd = p.group(1)
        attendees = _parse_attendees(comp)
        events.append({"meeting_id": mid, "pwd": pwd, "topic": summary,
                       "start_at": start_dt, "end_at": end_dt,
                       "duration_max_min": dur_min, "uid": uid,
                       "method": ev_method, "link": link, "location": loc,
                       "attendees": attendees})
    if require_link:
        return [e for e in events
                if e["meeting_id"] and e["start_at"] is not None]
    return events


def reschedule_missed_jobs() -> int:
    """Восстановление после рестарта api: in-memory APScheduler теряет
    отложенные записки launch:*, расписваем их заново для всех scheduled job.

    Просроченные в пределах LAUNCH_MAX_LATE_MIN идут сразу; более старые
    помечаются failed(launch_missed), чтобы бот не зашёл в чужой созвон.
    """
    with get_session() as s:
        ids = [j.id for j in s.execute(
            select(Job).where(Job.status == "scheduled")).scalars()]
    for jid in ids:
        try:
            schedule_job_for(jid)
        except Exception:  # noqa: BLE001 — одна упавшая job не ронит остальное
            continue
    return len(ids)


_scheduler: BackgroundScheduler | None = None


def get_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is None:
        from .tz import app_tz
        # cron (digest 09:00, health 09:00) — по локальному поясу, не по UTC.
        # misfire_grace_time=3600: дефолт APScheduler 1 с терял launch:<id>
        # при любой задержке планировщика (GIL/SQLite/пауза контейнера).
        _scheduler = BackgroundScheduler(
            timezone=app_tz(),
            job_defaults={"misfire_grace_time": 3600, "coalesce": True})
    return _scheduler


def launch_max_late_minutes() -> float:
    try:
        return float(settings.get("LAUNCH_MAX_LATE_MIN", "60") or 60)
    except ValueError:
        return 60.0


def start_too_late(start_at: dt.datetime | None,
                   now: dt.datetime | None = None) -> bool:
    """True — scheduled-встреча старше окна LAUNCH_MAX_LATE_MIN."""
    if start_at is None:
        return False
    limit = launch_max_late_minutes()
    if limit <= 0:
        return False
    now = now or dt.datetime.now(dt.timezone.utc)
    if start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=dt.timezone.utc)
    return (now - start_at).total_seconds() > limit * 60.0


def fail_stale_job(job_id: int, start_at: dt.datetime | None) -> None:
    from .pipeline import transition
    ts = start_at.isoformat() if start_at else "?"
    transition(job_id, "failed", fail_reason="launch_missed",
               event="launch_missed",
               error=f"встреча просрочена: start_at {ts}, "
                     f"порог {int(launch_max_late_minutes())} мин")


def schedule_job_for(job_id: int) -> None:
    """Поставить в очередь запуска: за BOT_PREJOIN до start_at (или сразу)."""
    from . import jobs_launch  # лок. import для избежания цикла
    with get_session() as s:
        job = s.get(Job, job_id)
        start_at = job.start_at
    if start_too_late(start_at):
        try:
            fail_stale_job(job_id, start_at)
        except Exception:  # noqa: BLE001 — статус мог уже смениться
            pass
        return
    prejoin = int(settings.get("BOT_PREJOIN_SECONDS", "420") or 420)
    nowts = dt.datetime.now(dt.timezone.utc)
    if start_at is None:
        run_at = nowts
    else:
        if start_at.tzinfo is None:
            start_at = start_at.replace(tzinfo=dt.timezone.utc)
        run_at = max(start_at - dt.timedelta(seconds=prejoin), nowts)
    jobs_launch.enqueue_launch(job_id, run_at)


def _cron_jobs() -> list[tuple[str, str, object, str]]:
    """(id, env-ключ, функция, дефолт) для перепланируемых cron-задач."""
    return [
        ("session_health", "SESSION_HEALTHCRON", session_health_job, "0 9 * * *"),
        ("alert_digest", "ALERT_DIGEST_CRON", digest_job, "0 9 * * *"),
    ]


def reschedule_cron_jobs() -> None:
    """Применяет SESSION_HEALTHCRON/ALERT_DIGEST_CRON без рестарта api."""
    sch = get_scheduler()
    for job_id, key, func, default in _cron_jobs():
        try:
            sch.remove_job(job_id)
        except Exception:  # noqa: BLE001 — job мог ещё не существовать
            pass
        spec = settings.get(key, default).strip()
        if spec:
            # аудит 12.2026: без явного timezone CronTrigger берёт локальную
            # зону процесса (случайный TZ контейнера), а не APP_TZ — cron
            # уезжал бы на чужой пояс при смене TZ или потере TZ= из compose
            from .tz import app_tz
            sch.add_job(func, CronTrigger.from_crontab(spec, timezone=app_tz()),
                        id=job_id, replace_existing=True)


def start_default_jobs() -> None:
    sch = get_scheduler()
    settings.refresh_if_stale()
    reschedule_cron_jobs()
    # каждые 5 минут: review timeouts + dispatch уведомлений
    sch.add_job(maintenance_job, "interval", minutes=5, id="maintenance",
                replace_existing=True)
    # почта: тик раз в минуту, реальный интервал — MAIL_POLL_MIN
    sch.add_job(mail_sync_job, "interval", minutes=1, id="mail_sync",
                replace_existing=True)
    if not sch.running:
        sch.start()


def mail_sync_job() -> None:
    """Опрос почтового ящика (расписание из ICS-приглашений)."""
    settings.refresh_if_stale()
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
    """Health-check Zoom-сессии: проверка через web-bot queue."""
    settings.refresh_if_stale()
    from . import jobs_launch
    jobs_launch.request_session_healthcheck()


def digest_job() -> None:
    settings.refresh_if_stale()
    NotifyService().build_digest()


def maintenance_job() -> None:
    settings.refresh_if_stale()
    from .pipeline import (expire_confirm_end_requests, retention_purge,
                           review_timeout_check, stalled_launching_watch,
                           stalled_processing_watch, stalled_recording_watch)
    from .uploads import gc_stale_uploads
    try:
        review_timeout_check()
    except Exception:  # noqa: BLE001 — один шаг не должен пропускать остальные
        log.exception("review_timeout_check failed")
    try:
        from .speaker_backfill import request_profile_repair
        request_profile_repair()
    except Exception:  # noqa: BLE001 — авто-ремонт эталонов не ронит тик
        log.exception("request_profile_repair failed")
    try:
        expire_confirm_end_requests()
    except Exception:  # noqa: BLE001 — expiry не должен ронить maintenance
        log.exception("expire_confirm_end_requests failed")
    try:
        stalled_launching_watch()
    except Exception:  # noqa: BLE001 — watchdog не должен ронить maintenance
        log.exception("stalled_launching_watch failed")
    try:
        stalled_recording_watch()
    except Exception:  # noqa: BLE001 — watchdog не должен ронить maintenance
        log.exception("stalled_recording_watch failed")
    try:
        stalled_processing_watch()
    except Exception:  # noqa: BLE001 — P1-1: sweeper не ронит maintenance
        log.exception("stalled_processing_watch failed")
    try:
        from .split import repair_orphan_reviews
        repair_orphan_reviews()
    except Exception:  # noqa: BLE001 — миграция уточнений не ронит maintenance
        log.exception("repair_orphan_reviews failed")
    try:
        from .session_health import drain_results
        drain_results()
    except Exception:  # noqa: BLE001 — health-check не ронит maintenance
        log.exception("session health drain failed")
    try:
        NotifyService().dispatch_pending()
    except Exception:  # noqa: BLE001 — отказ SMTP/рендера не ронит остаток тика
        log.exception("dispatch_pending failed")
    try:
        from .jobs_launch import drain_pending_commands
        drain_pending_commands()
    except Exception:  # noqa: BLE001 — P3-18: fallback-канал не ронит maintenance
        log.exception("drain_pending_commands failed")
    try:
        gc_stale_uploads()
    except Exception:  # noqa: BLE001 — GC не должен ронить maintenance
        log.exception("gc_stale_uploads failed")
    try:
        retention_purge()
    except Exception:  # noqa: BLE001 — P2-6: retention не ронит maintenance
        log.exception("retention_purge failed")
    try:
        from .export import retry_pending_exports
        retry_pending_exports()
    except Exception:  # noqa: BLE001 — export не должен ронить maintenance
        log.exception("retry_pending_exports failed")


# статусы, из которых CANCEL .ics ещё имеет смысл (совпадает с mail_sync и
# planer_sync): done/failed/cancelled уже не «запланированы»
ICS_CANCEL_STATUSES = ("scheduled", "launching", "recording", "uploading")


def _cancel_ics_job(uid: str) -> int | None:
    """Отменить ранее импортированную по UID встречу (P2-9).

    Повторяет политику mail-sync: отменяем только встречи, созданные этим же
    источником (`created_by=ics`), только из отменяемых статусов и допустимым
    переходом через `cancel_job` (recording/launching получают stop-команду,
    processing/done не трогаем). Возвращает id отменённой встречи или None.
    """
    from .jobs_api import cancel_job
    with get_session() as s:
        job = s.scalars(select(Job).where(Job.ics_uid == uid).limit(1)).first()
        if job is None:
            return None
        job_id, status, created_by = job.id, job.status, job.created_by
    if created_by != "ics":
        log.info("ics: CANCEL для UID %s принадлежит встрече #%s (%s), "
                 "не трогаем", uid, job_id, created_by)
        return None
    if status not in ICS_CANCEL_STATUSES:
        log.info("ics: CANCEL для #%s в статусе %s — пропуск",
                 job_id, status)
        return None
    if cancel_job(job_id) is None:
        return None
    try:
        with get_session() as s:
            s.add(SessionEvent(job_id=job_id, event="ics_cancelled",
                               detail=f"ICS CANCEL: {uid}"[:1000]))
            s.commit()
    except Exception as e:  # noqa: BLE001 — журнал не должен ронять импорт
        log.warning("ics: failed to record cancel event for #%s: %s",
                    job_id, e)
    return job_id


def import_ics(text: str, events: list[dict] | None = None) -> int:
    """Import VEVENT'ов в Job'ы. P3-17: события с UID, который уже в БД,
    пропускаются (dedup) — повесь один календарь два раза и не получи
    дублей. Без UID (редкий generators) — как раньше, создаётся.

    P2-9: METHOD:CANCEL / STATUS:CANCELLED не создаёт встречу, а отменяет
    ранее импортированную по тому же UID (как mail-sync делает для писем).

    events — уже разобранный parse_ics(text, require_link=False) (роут
    валидирует файл заранее и не парсит его второй раз). События без
    Zoom-ссылки/времени отбрасываются здесь — тот же фильтр, что у
    parse_ics(require_link=True)."""
    from .jobs_api import create_job
    from sqlalchemy import select as _select
    from .models import Job
    with get_session() as s:
        known_uids = {u for (u,) in s.execute(
            _select(Job.ics_uid).where(Job.ics_uid.is_not(None)))}
    count = 0
    skipped = 0
    cancelled = 0
    src = parse_ics(text, require_link=False) if events is None else events
    for ev in src:
        uid = (ev.get("uid") or "").strip() or None
        method = (ev.get("method") or "REQUEST").upper()
        if method == "CANCEL":
            # отмена не создаёт встречу: гасим уже запланированную по UID
            if uid and _cancel_ics_job(uid) is not None:
                cancelled += 1
            else:
                skipped += 1
            continue
        if method not in ("REQUEST", "PUBLISH", ""):
            # REPLY (PARTSTAT участника) встречу не создаёт
            skipped += 1
            continue
        if not ev.get("meeting_id") or ev.get("start_at") is None:
            # аналог require_link=True у parse_ics
            skipped += 1
            continue
        if uid and uid in known_uids:
            skipped += 1
            continue
        try:
            # DTEND из календаря — плановый конец, а не жёсткий лимит записи:
            # совещание может идти дольше, а web-bot должен остаться в комнате
            # при звуке (для .ics duration_max_min раньше обрывал запись в
            # DTEND). Жёсткий лимит задаётся отдельно через API.
            # Вырожденный/отсутствующий DTEND (<= DTSTART) — без планового
            # конца: create_job отклонил бы end_at <= start_at и событие
            # потерялось бы.
            start_at = ev["start_at"]
            end_at = ev.get("end_at")
            if end_at is not None:
                try:
                    if start_at is None or end_at <= start_at:
                        end_at = None
                except TypeError:  # несравнимые naive/aware — не рискуем
                    end_at = None
            job = create_job(meeting_id=ev["meeting_id"], pwd=ev["pwd"],
                             topic=ev["topic"], start_at=start_at,
                             end_at=end_at,
                             created_by="ics", ics_uid=uid,
                             attendees=ev.get("attendees") or None)
            if uid:
                known_uids.add(uid)
            count += 1
            del job
        except Exception as e:  # noqa: BLE001 — пропускаем некорректные события
            log.warning("ics: skipped event %r (%s): %s",
                        ev.get("topic"), ev.get("uid"), e)
            continue
    if cancelled:
        log.info("ics: cancelled by UID: %s", cancelled)
    if skipped:
        log.info("ics: skipped events: %s", skipped)
    return count
