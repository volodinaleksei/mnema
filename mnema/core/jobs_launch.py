"""Start Job: передача в web-bot через redis, контроль запусков.

web-bot вычитывает очередь mnema:launch; выполняет заход и пишет статусы
обратно по REST api (POST /api/jobs/{id}/events и PATCH status — внутренние
endpoints).
"""
from __future__ import annotations

import datetime as dt
import json
import os

from sqlalchemy import exists, select, update

from . import settings
from .db import get_session
from .models import Job, SessionEvent
from .queue import get_queue

LAUNCH_QUEUE_KEY = "mnema:launch"
STOP_QUEUE_KEY = "mnema:stop"
HEALTHCHECK_KEY = "mnema:session_healthcheck"
SALVAGE_QUEUE_KEY = "mnema:salvage"

# Аудит 12.2026 (reschedule запущенной встречи): cancel_job переводит job в
# cancelled сразу, но web-bot выходит из комнаты и финализирует запись десятки
# секунд — stop ещё не подтверждён. Встреча той же комнаты, запущенная в этом
# окне, посадит второй Chromium в тот же созвон (gate комнаты считает только
# launching/recording). Поэтому запуск откладывается на STOP_GRACE_S после
# последнего события cancelled у встречи той же комнаты.
STOP_GRACE_S = 180


def room_stop_grace_remaining(job_id: int) -> int:
    """Сколько секунд grace ещё действует для комнаты job_id (0 — нет).

    Fail-closed при сбое БД: возвращает полный STOP_GRACE_S, а не 0.
    Вызывающие при grace>0 не гасят встречу, а откладывают push
    (_reschedule_push / pending drain): одна отложенная попытка лучше
    риска пустить второй Chromium в комнату, где stop отменённой
    встречи ещё не подтверждён."""
    from sqlalchemy import select
    try:
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is None or not job.zoom_meeting_id:
                return 0
            now = dt.datetime.now(dt.timezone.utc)
            cutoff = now - dt.timedelta(seconds=STOP_GRACE_S)
            # Только отмена реально запущенной встречи (launching/recording):
            # у неё есть событие status:launching (его пишут и захват слота,
            # и web-bot). Отмена scheduled-встречи бота в комнате не было —
            # grace для неё ложный.
            launched = select(SessionEvent.job_id).where(
                SessionEvent.event == "status:launching")
            ts = s.scalars(
                select(SessionEvent.ts)
                .join(Job, Job.id == SessionEvent.job_id)
                .where(Job.zoom_meeting_id == job.zoom_meeting_id,
                       Job.id != job_id,
                       Job.status == "cancelled",
                       Job.id.in_(launched),
                       SessionEvent.event == "cancelled",
                       SessionEvent.ts >= cutoff)
                .order_by(SessionEvent.ts.desc()).limit(1)
            ).first()
            if ts is None:
                return 0
            # SQLite отдаёт naive datetime — приводим к UTC, иначе
            # вычитание с aware now бросает TypeError (аудит-фикс)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.timezone.utc)
            elapsed = (now - ts).total_seconds()
            return max(0, int(STOP_GRACE_S - elapsed))
    except Exception:  # noqa: BLE001 — сбой БД: fail-closed, grace полный
        # 0 означало бы «grace нет — пушим»; при неизвестном состоянии
        # комнаты лучше отложить push на STOP_GRACE_S (вызывающие
        # перепланируют, встреча не теряется)
        return STOP_GRACE_S


def room_busy_gate_enabled() -> bool:
    """kill-switch ROOM_BUSY_GATE (по умолчанию включён)."""
    return settings.get_bool("ROOM_BUSY_GATE", True)


def find_room_busy(job_id: int) -> tuple[int, str] | None:
    """Другой активный job (launching/recording) в ТОЙ ЖЕ комнате (тот же
    zoom_meeting_id) — носитель занятости. Возврат (busy_job_id, status) или
    None. Сбой БД считается «комната свободна» (fail-open): не должен
    блокировать запуск."""
    from sqlalchemy import select
    try:
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is None or not job.zoom_meeting_id:
                return None
            busy = s.scalars(
                select(Job)
                .where(Job.zoom_meeting_id == job.zoom_meeting_id,
                       Job.id != job.id,
                       Job.status.in_(("launching", "recording")))
                .order_by(Job.id).limit(1)
            ).first()
            return (busy.id, busy.status) if busy is not None else None
    except Exception:  # noqa: BLE001 — нет БД/не попали в запрос: не блокируем
        return None


PLANNED_SOURCES = ("mail", "planer", "ics")


def _log_schedule_overlap(busy_id: int, busy_status: str, job_id: int) -> None:
    """Событие в журнал идущей записи: по расписанию должна была начаться
    следующая плановая встреча той же комнаты, но запись продолжается.

    Только для плановых источников (`created_by` как в planned_boundaries),
    чтобы ручной/служебный room_busy не выдавался за границу расписания.
    Дубли по паре (busy_id, job_id) отсекаются. Best effort: сбой записи
    события не должен ломать gate запуска."""
    if busy_status != "recording":
        return
    try:
        from sqlalchemy import select
        from .models import Job, SessionEvent
        from .tz import fmt_local
        from .validation import EVENT_DETAIL_MAX, clip_str
        with get_session() as s:
            busy = s.get(Job, busy_id)
            other = s.get(Job, job_id)
            if busy is None or busy.status != "recording" or other is None:
                return
            if (other.created_by not in PLANNED_SOURCES
                    or other.parent_job_id is not None
                    or other.source == "split"):
                return
            if other.status != "failed" or other.fail_reason != "room_busy":
                return
            marker = f"встреча #{job_id} "
            dup = s.scalars(select(SessionEvent.id).where(
                SessionEvent.job_id == busy_id,
                SessionEvent.event == "schedule_overlap",
                SessionEvent.detail.contains(marker),
            ).limit(1)).first()
            if dup is not None:
                return
            start = fmt_local(other.start_at, "%H:%M") if other.start_at else ""
            topic = (other.topic or "").strip()
            detail = ("по расписанию"
                      + (f" в {start}" if start else "")
                      + f" должна была начаться другая встреча #{job_id}"
                      + (f" «{topic}»" if topic else "")
                      + " — запись продолжена")
            detail = clip_str(detail, EVENT_DETAIL_MAX,
                              field="session_event.detail")
            s.add(SessionEvent(job_id=busy_id, event="schedule_overlap",
                               detail=detail))
            s.commit()
    except Exception:  # noqa: BLE001 — журнал не должен ломать запуск
        import logging
        logging.getLogger("mnema.jobs_launch").exception(
            "schedule_overlap: не удалось записать событие в job %s", busy_id)


def fail_if_room_busy(job_id: int) -> bool:
    """Gate запуска: в комнате уже пишет другая встреча — второй агент
    в неё не заходит. Новая job фейлится с fail_reason=room_busy (пишем
    оператору); True — запуск гасим, push делать нельзя.

    Типичный случай: предыдущий созвон затянут и наш же бот сидит в
    нём до тишины (silenceEndTimeoutMin) — второй заход в ту же комнату лишь
    испортил бы обе записи (два микрофона, один звук, диаризация/split всё
    перепутает). Схожие встречи подряд в одной комнате позже разберёт
    split.py по границам, если это одна непрерывная запись."""
    if not room_busy_gate_enabled():
        return False
    busy = find_room_busy(job_id)
    if busy is None:
        return False
    busy_id, busy_status = busy
    from .pipeline import transition
    marked = False
    try:
        transition(job_id, "failed", fail_reason="room_busy", event="room_busy",
                   error=f"комната занята: встреча #{busy_id} уже идёт "
                         f"({busy_status}) — второй агент не заходит")
        marked = True
    except ValueError:
        pass  # status уже сменился (например cancelled) — push всё равно не нужен
    except Exception:  # noqa: BLE001 — сбой БД при переходе: не роняем scheduler,
        import logging    # но и не пишем в очередь (агент всё равно не нужен)
        logging.getLogger("mnema.jobs_launch").exception(
            "room_busy: не удалось пометить job %s failed (занят встречей %s)",
            job_id, busy_id)
    if marked:
        _log_schedule_overlap(busy_id, busy_status, job_id)
    return True


def _job_is_scheduled(job_id: int) -> bool:
    """Запускать можно только status scheduled. Защита от отменённой/
    уже запущенной встречи: date-job APScheduler переживает cancel."""
    try:
        with get_session() as s:
            job = s.get(Job, job_id)
            return job is not None and job.status == "scheduled"
    except Exception:  # noqa: BLE001 — нет БД: не пушить вслепую
        return False


def _claim_launch_in(s, job_id: int) -> bool:
    """Атомарный захват слота запуска в открытом сеансе `s` (без commit).

    Условный UPDATE scheduled->launching, в котором проверка комнаты
    (нет другого job с тем же zoom_meeting_id в launching/recording)
    выполнена тем же выражением. Закрывает гонку аудита 12.2026 (H6):
    две встречи одной комнаты с одинаковым стартом раньше обе проходили
    check-then-push gate (обе ещё scheduled — web-bot ещё не успел
    поставить launching), и оба payload'а летели в очередь — два браузера
    в одной комнате. Проигравший захвата не пушится: вызывающий сторона
    вызывает fail_if_room_busy (отметит room_busy, если комната занята).

    ROOM_BUSY_GATE=0 — проверка комнаты пропускается (kill-switch), сам
    захват остаётся: защита от двойного пуша одного job.

    На SQLite условный UPDATE атомарен (write-лок на выражение); на
    Postgres READ COMMITTED два параллельных UPDATE...WHERE NOT EXISTS
    могут пройти оба (снимок на старте выражения) — сериализуем advisory-локом
    комнаты до самого UPDATE."""
    from sqlalchemy import text
    job = s.get(Job, job_id)
    if job is None or job.status != "scheduled":
        return False
    zid = job.zoom_meeting_id
    conds = [Job.id == job_id, Job.status == "scheduled"]
    if zid and room_busy_gate_enabled():
        if s.get_bind().dialect.name == "postgresql":
            s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:z))"),
                      {"z": str(zid)})
        conds.append(~exists(select(Job.id).where(
            Job.zoom_meeting_id == zid, Job.id != job_id,
            Job.status.in_(("launching", "recording")))))
    res = s.execute(update(Job).where(*conds).values(status="launching"))
    if res.rowcount != 1:
        return False
    # Событие то же, что пишет web-bot своим POST /status launching:
    # теперь /status вернёт "already" (статус уже launching), а в журнале
    # встречи запись о входе в запуск остаётся.
    s.add(SessionEvent(job_id=job_id, event="status:launching",
                       detail="статус: launching (запуск поставлен в очередь)"))
    return True


def _claim_launch_slot(job_id: int) -> bool:
    """_claim_launch_in в собственном сеансе (с commit). Сбой БД —
    False + громкий лог (fail-closed: лучше не пустить, чем дать два
    захода в комнату; повторная попытка — retry/pending_commands)."""
    import logging
    try:
        with get_session() as s:
            ok = _claim_launch_in(s, job_id)
            s.commit()
            return ok
    except Exception:  # noqa: BLE001 — нет БД: запуск не пушим, но и не роняем
        logging.getLogger("mnema.jobs_launch").exception(
            "launch #%s: не удалось захватить слот запуска", job_id)
        return False


def _release_claim(job_id: int) -> None:
    """Отменить захват после неудачного push: launching -> scheduled
    (переход разрешён), чтобы retry/fallback/drain переняли слот заново,
    а комната не оставалась «занятой» job, которая фактически не
    поставлена в очередь. Условно по статусу: если бот успел принять
    payload (неоднозначный сбой push), статус уже ушёл вперёд — no-op."""
    import logging
    try:
        with get_session() as s:
            s.execute(update(Job)
                      .where(Job.id == job_id, Job.status == "launching")
                      .values(status="scheduled"))
            s.commit()
    except Exception:  # noqa: BLE001 — не роняем retry-логику
        logging.getLogger("mnema.jobs_launch").exception(
            "launch #%s: не удалось отменить захват слота", job_id)


def _push_launch(job_id: int, run_at: dt.datetime,
                 remaining: int) -> None:
    """Одна попытка push + (P1-3) retry через 60 s при redis-blip. Вместо
    бывшего `except: pass` (тихая потеря встречи): пока остались попытки —
    пересоздаём APScheduler-datejob; после исчерпания — fallback в
    pending_commands (maintenance.drain доставит, когда redis оживёт) и
    громкий log."""
    import logging
    log = logging.getLogger("mnema.jobs_launch")
    grace = room_stop_grace_remaining(job_id)
    if grace > 0:
        # Недавно отменённая встреча той же комнаты ещё могла не выйти
        # (stop не подтверждён) — откладываем push, не тратя попытки.
        # run_at — исходное плановое время: его нельзя подменять на now,
        # иначе payload/compose увидят ложное время старта.
        log.warning("launch #%s: grace %ss после отмены встречи той же "
                    "комнаты — push отложен", job_id, grace)
        now = dt.datetime.now(dt.timezone.utc)
        run_at_aware = (run_at.replace(tzinfo=dt.timezone.utc)
                        if run_at.tzinfo is None else run_at)
        run_date = max(run_at_aware, now + dt.timedelta(seconds=grace))
        _reschedule_push(job_id, run_date, remaining, run_at)
        return
    if not _job_is_scheduled(job_id):
        log.info("launch #%s: status is not scheduled — push cancelled", job_id)
        return
    if not _claim_launch_slot(job_id):
        # Слот не захвачен: комната занята (fail_if_room_busy пометит
        # room_busy) либо статус сменился сам собой / сбой БД — не пушим.
        if fail_if_room_busy(job_id):
            return
        log.warning("launch #%s: слот запуска не захвачен — push отменён",
                    job_id)
        return
    if _queue_push(LAUNCH_QUEUE_KEY,
                   {"job_id": job_id, "run_at": run_at.isoformat()}):
        return
    _release_claim(job_id)  # retry/drain переняют слот заново
    if remaining > 1:
        log.warning("launch #%s: redis unavailable, re-push in 60 s "
                    "(attempts left: %s)", job_id, remaining - 1)
        _reschedule_push(job_id,
                         dt.datetime.now(dt.timezone.utc)
                         + dt.timedelta(seconds=60), remaining - 1, run_at)
    else:
        _fallback_command("launch", job_id,
                          f"push исчерпан ({remaining} попыток)")
        log.error("launch #%s: redis unavailable after 30 attempts — moved to "
                  "pending_commands (delivered on recovery)",
                  job_id)


def _reschedule_push(job_id: int, run_date: dt.datetime,
                     remaining: int, run_at: dt.datetime) -> None:
    """Отложенный повтор push (redis-blip / stop-grace): APScheduler, при его
    отсутствии — fallback в pending_commands. run_at — исходное плановое
    время встречи, сохраняется через все retry (аудит 12.2026)."""
    from .scheduler import get_scheduler
    try:
        get_scheduler().add_job(
            _push_launch, trigger="date", run_date=run_date,
            id=f"launch:{job_id}:retry", replace_existing=True,
            kwargs={"job_id": job_id,
                    "run_at": run_at,
                    "remaining": remaining})
    except Exception:  # noqa: BLE001 — нет планировщика: идём в fallback
        _fallback_command("launch", job_id, "push отложен: нет планировщика")


def enqueue_launch(job_id: int, run_at: dt.datetime) -> bool:
    """Start по времени: если время наступило — прямо в redis-list (с retry);
    иначе — APScheduler (в api) вызовет _push_launch в нужное время.

    Перед каждым реальным push — gate комнаты (fail_if_room_busy): если к
    моменту старта комната занята нашей же идущей записью, job фейлится
    и в очередь НЕ попадает. P1-3: отказ redis больше не тихая потеря —
    _push_launch пересоздаёт себя с retry."""
    if not _job_is_scheduled(job_id):
        return False
    from .scheduler import start_too_late, fail_stale_job
    with get_session() as s:
        job = s.get(Job, job_id)
        start_at = job.start_at if job is not None else None
    if start_too_late(start_at):
        try:
            fail_stale_job(job_id, start_at)
        except Exception:  # noqa: BLE001 — статус мог уже смениться
            pass
        return False
    now = dt.datetime.now(dt.timezone.utc)
    delay = (run_at - now).total_seconds()
    retries = int(settings.get("LAUNCH_PUSH_RETRIES", "30") or 30)
    if delay <= 0:
        grace = room_stop_grace_remaining(job_id)
        if grace > 0:
            # stop-grace: недавно отменённая встреча той же комнаты ещё в
            # комнате (stop не подтверждён web-bot'ом) — откладываем уже
            # наступивший push на конец grace. Будущие встречи не трогаем:
            # они штатно ждут своего run_at (grace проверит _push_launch).
            _reschedule_push(job_id, now + dt.timedelta(seconds=grace),
                             retries, run_at)
            return False
        # Атомарный захват слота (H6 аудита 12.2026): две встречи одной
        # комнаты с одинаковым стартом больше не проходят gate параллельно —
        # условный UPDATE scheduled->launching с проверкой комнаты в том же
        # выражении. Проигравший помечается room_busy (как и раньше).
        if not _claim_launch_slot(job_id):
            fail_if_room_busy(job_id)
            return False
        if _queue_push(LAUNCH_QUEUE_KEY,
                       {"job_id": job_id, "run_at": run_at.isoformat()}):
            return True
        _release_claim(job_id)  # retry/drain переняют слот заново
        # redis-blip на старте сразу: не теряем, план retry (если APScheduler
        # есть; в worker-immediate его нет → тогда True но тихо, но log в push)
        from .scheduler import get_scheduler
        try:
            get_scheduler().add_job(
                _push_launch, trigger="date",
                run_date=now + dt.timedelta(seconds=60),
                id=f"launch:{job_id}:retry", replace_existing=True,
                kwargs={"job_id": job_id, "run_at": run_at,
                        "remaining": retries - 1})
        except Exception:  # noqa: BLE001 — нет планировщика: push уже залогован
            pass
        return False
    from .scheduler import get_scheduler
    sch = get_scheduler()
    sch.add_job(_push_launch, trigger="date", run_date=run_at,
                id=f"launch:{job_id}", replace_existing=True,
                kwargs={"job_id": job_id, "run_at": run_at,
                        "remaining": retries})
    return True


def _queue_push(key: str, payload: dict) -> bool:
    try:
        from redis import Redis
        from .queue import redis_url
        Redis.from_url(redis_url(), socket_connect_timeout=2).lpush(
            key, json.dumps(payload))
        return True
    except Exception:
        return False


def _fallback_command(cmd: str, job_id: int, reason: str | None) -> None:
    """P3-18: redis лежит — команда не теряется, а ждёт в БД;
    drain_pending_commands() отнесёт её, когда redis оживёт."""
    import logging
    from .db import get_session
    from .models import PendingCommand
    try:
        with get_session() as s:
            dup = s.scalars(select(PendingCommand).where(
                PendingCommand.cmd == cmd,
                PendingCommand.job_id == job_id,
                PendingCommand.status == "pending")).first()
            if dup is None:
                s.add(PendingCommand(cmd=cmd, job_id=job_id, reason=reason))
                s.commit()
        logging.getLogger("mnema.jobs_launch").warning(
            "%s #%s: redis недоступен — команда записана в БД (будет повторена)",
            cmd, job_id)
    except Exception:  # noqa: BLE001 — нет ни redis, ни БД: не роняем себя
        logging.getLogger("mnema.jobs_launch").exception(
            "%s #%s: не удалось записать fallback-команду", cmd, job_id)


def request_stop(job_id: int, reason: str | None = None) -> bool:
    payload = {"job_id": job_id}
    if reason:
        payload["reason"] = reason
    if _queue_push(STOP_QUEUE_KEY, payload):
        return True
    _fallback_command("stop", job_id, reason)
    return False


def request_session_healthcheck() -> bool:
    return _queue_push(HEALTHCHECK_KEY,
                       {"ts": dt.datetime.now(dt.timezone.utc).isoformat()})


def request_salvage(job_id: int, reason: str | None = None) -> bool:
    """Поставить задачу в Salvage очередь web-bot: web-bot пробежит сырые
    сегменты в /data/jobs/<id>/, сбережёт их в raw.webm/meeting.wav/meeting.mp3
    и сообщит finished. Используется watchdog-цикла (stalled recording).

    P3-18: при недоступном redis команда пишется в pending_commands и
    будет повторена maintenance_job — раньше она тихо терялась."""
    payload = {"job_id": job_id}
    if reason:
        payload["reason"] = reason
    if _queue_push(SALVAGE_QUEUE_KEY, payload):
        return True
    _fallback_command("salvage", job_id, reason)
    return False


def drain_pending_commands(limit: int = 20) -> int:
    """P3-18: повторяет stop/salvage, наждавшихся в БД пока redis был
    недоступен. Возвращает число отправленных команд. Stale-команды
    (job уже в терминальном статусе) гасятся без push-а.

    Для launch действует тот же атомарный захват слота, что и в основном
    пути (H6 аудита 12.2026): две pending-команды одной комнаты не должны
    дать два захода.

    Аудит 12.2026: каждая команда обрабатывается в КОРОТКОЙ транзакции, а
    _queue_push (socket_connect_timeout=2 с на команду) выполняется вне
    транзакции. Раньше весь батч шёл под одним write-локом SQLite — при
    мёртвом redis (когда очередь pending как раз и полная) лок держался до
    ~2×limit секунд и писательные транзакции worker'а падали с
    `database is locked`. fail_if_room_busy тоже вызывается после commit
    своей транзакции (он открывает свою сессию)."""
    from .db import get_session
    from .models import Job, PendingCommand
    sent = 0
    with get_session() as s:
        rows = [(pc.id, pc.cmd, pc.job_id, pc.reason) for pc in s.scalars(
            select(PendingCommand).where(
                PendingCommand.status == "pending").order_by(
                PendingCommand.id).limit(limit)).all()]
    for pc_id, cmd, job_id, reason in rows:
        if cmd == "launch":
            # stop-grace: недавно отменённая встреча той же комнаты могла
            # ещё не выйти — команду оставляем pending до следующего drain
            if room_stop_grace_remaining(job_id) > 0:
                continue
            # захват слота (условный UPDATE) — короткая транзакция,
            # коммитим ДО push
            with get_session() as s:
                job = s.get(Job, job_id)
                stale = (job is None
                         or job.status in ("done", "cancelled", "failed")
                         or job.status != "scheduled")
                claimed = False
                if not stale:
                    claimed = _claim_launch_in(s, job_id)
                    if not claimed:
                        stale = True
                if stale:
                    s.execute(update(PendingCommand)
                              .where(PendingCommand.id == pc_id,
                                     PendingCommand.status == "pending")
                              .values(status="expired"))
                s.commit()
            if not claimed:
                # комната занята либо статус ушёл: команда не нужна;
                # job'у сообщит room_busy уже без держимого лока
                fail_if_room_busy(job_id)
                continue
        else:
            with get_session() as s:
                job = s.get(Job, job_id)
                if job is None or job.status in ("done", "cancelled", "failed"):
                    s.execute(update(PendingCommand)
                              .where(PendingCommand.id == pc_id,
                                     PendingCommand.status == "pending")
                              .values(status="expired"))
                    s.commit()
                    continue
        payload: dict = {"job_id": job_id}
        if reason:
            payload["reason"] = reason
        if cmd == "launch":
            # run_at из прошлого — web-bot всё равно запускает сразу
            payload["run_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        key = {"stop": STOP_QUEUE_KEY,
               "salvage": SALVAGE_QUEUE_KEY,
               "launch": LAUNCH_QUEUE_KEY}[cmd]
        ok = _queue_push(key, payload)  # вне транзакции: 2 с таймаут не держит лок
        with get_session() as s:
            pc = s.get(PendingCommand, pc_id)
            if pc is not None and pc.status == "pending":
                pc.attempts += 1
                if ok:
                    pc.status = "pushed"
                    pc.pushed_ts = dt.datetime.now(dt.timezone.utc)
                elif cmd == "launch":
                    # push не удался — слот освобождаем, следующий drain
                    # переняет его заново (команда остаётся pending)
                    s.execute(update(Job)
                              .where(Job.id == job_id,
                                     Job.status == "launching")
                              .values(status="scheduled"))
            s.commit()
        if ok:
            sent += 1
    return sent


def get_launch_payloads(limit: int = 10, pop: bool = True) -> list[dict]:
    """Для тестов и dev: пять из очереди прямо."""
    try:
        from redis import Redis
        from .queue import redis_url
        r = Redis.from_url(redis_url())
        out = []
        for _ in range(limit):
            item = r.rpop(LAUNCH_QUEUE_KEY) if pop else None
            if item is None:
                break
            out.append(json.loads(item))
        return out
    except Exception:
        return []
