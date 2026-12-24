"""Оркестрация конвейера и валидные переходы статусов (HT-2).

scheduled -> launching -> recording -> processing -> awaiting_llm? ->
awaiting_review? -> done | failed. Retry шагов с backoff; повтор processing
идемпотентен (HT-2): сегм/протокол пересоздаются с нуля.
"""
from __future__ import annotations

import datetime as dt
import logging
import os

from sqlalchemy import select

from . import settings
from .db import get_session
from .models import (AudioFile, ConfirmEndRequest, JOB_STATUSES, Job,
                     Notification, Protocol, ReviewRequest, SessionEvent)
from .notify import NotifyService

log = logging.getLogger("mnema.pipeline")

# JOB_STATUSES из models.py — SSOT по составу статусов (аудит 12.2026:
# константы объявлялись, но не использовались). Матрица ниже — единственное
# место с правилами переходов; соответствие состава фиксируют тесты
# (tests/test_transitions_matrix.py).
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "scheduled": {"launching", "processing", "cancelled", "failed",
                  "uploading"},
    "launching": {"recording", "processing", "failed", "scheduled",
                   "cancelled"},
    "recording": {"processing", "failed", "cancelled"},
    "uploading": {"processing", "failed", "cancelled"},
    "processing": {"awaiting_llm", "awaiting_review", "done", "failed",
                   "cancelled"},
    "awaiting_llm": {"processing", "done", "failed"},
    "awaiting_review": {"done", "processing", "failed"},
    "done": {"processing"},
    "failed": {"processing", "uploading", "scheduled"},
    "cancelled": set(),
}


class TransitionRace(Exception):
    """Статус изменился параллельным писателем между проверяющим чтением и
    коммитом (условный UPDATE не затронул ни одной строки)."""


def _check_transition(cur: str, new_status: str, attempt: int) -> None:
    """Валидация перехода с учётом гонки (P2-8). Переход в тот же статус
    (два одновременных /finished: один выиграл между нашим чтением и UPDATE,
    или мы видим его результат при первом же перечтении) — это не ошибка
    логики, а штатное "уже там": инвариантен TransitionRace -> в api ответ
    'already', а не ValueError/500. Иные недопустимые переходы — ValueError."""
    if cur == new_status:
        raise TransitionRace(f"уже в {new_status}")
    if new_status not in JOB_STATUSES:
        # ловит опечатки статуса раньше, чем «недопустимый переход»
        raise ValueError(f"Неизвестный статус: {new_status!r}")
    if new_status not in ALLOWED_TRANSITIONS.get(cur, set()):
        raise ValueError(f"Недопустимый переход статуса: {cur} -> {new_status}")


def transition(job_id: int, new_status: str, *, error: str | None = None,
               fail_reason: str | None = None, event: str | None = None,
               notify: bool = True,
               screenshot_path: str | None = None,
               attempts: int | None = None,
               expected_from: str | None = None) -> Job:
    """Перевести job в new_status по матрице ALLOWED_TRANSITIONS.

    expected_from ограничивает исходный статус: если параллельный writer уже
    увёл job в другой статус (например, failed -> launching), переход
    прерывается TransitionRace вместо повторного применения по матрице.
    """
    from sqlalchemy import update
    # TOCTOU-гонку (check-then-act в одной транзакции виден snapshot, но
    # второй коммит перетрёт первый) закрываем условным UPDATE ... WHERE
    # status = :cur: если параллельный writer сменил статус раньше нас, rowcount
    # = 0 и мы поднимаем TransitionRace вместо тихого переопределения.
    for attempt in range(3):
        with get_session() as s:
            job = s.get(Job, job_id)
            if job is None:
                raise KeyError(job_id)
            cur = job.status
            if expected_from is not None and cur != expected_from:
                raise TransitionRace(
                    f"job {job_id}: ожидался статус {expected_from}, "
                    f"текущий {cur}")
            _check_transition(cur, new_status, attempt)
            sets: dict = {"status": new_status}
            if error:
                sets["error"] = error
            if fail_reason:
                sets["fail_reason"] = fail_reason
            if attempts is not None:
                sets["join_attempts"] = attempts
            now = dt.datetime.now(dt.timezone.utc)
            if new_status == "recording" and job.started_ts is None:
                sets["started_ts"] = now
            if new_status in ("done", "failed"):
                sets["ended_ts"] = now
            res = s.execute(
                update(Job).where(Job.id == job_id, Job.status == cur)
                .values(**sets))
            if res.rowcount == 0:
                s.rollback()
                continue  # параллельный writer выиграл — перечитать и проверить снова
            if event:
                s.add(SessionEvent(job_id=job_id, event=event,
                                   detail=f"статус: {new_status}"))
            s.commit()
            s.refresh(job)
            snap = dict(id=job.id, topic=job.topic, mid=job.zoom_meeting_id,
                        attempts=job.join_attempts)
            break
    else:
        raise TransitionRace(f"job {job_id}: статус не дал перейти в {new_status}")
    if new_status == "failed" and fail_reason and notify:
        NotifyService().enqueue_job_failed(
            job_id=snap["id"], topic=snap["topic"], meeting_id=snap["mid"],
            fail_reason=fail_reason, attempts=snap["attempts"],
            screenshot_path=screenshot_path)
    if new_status == "awaiting_llm":
        _notify_awaiting_llm(job_id)
    if new_status == "done" and notify:
        _notify_protocol_ready(job_id)
    return job


def _notify_awaiting_llm(job_id: int) -> None:
    ns = NotifyService()
    with get_session() as s:
        job = s.get(Job, job_id)
        topic = job.topic
    ns.enqueue("awaiting_llm",
               f"[Mnema] Стенограмма готова, LLM недоступен: {topic}",
               f"Встреча: {topic or '(без темы)'}\n"
               "Стенограмма сформирована, структурирование отложено "
               "(LLM не настроен или недоступен). Донастройте LLM и запустите "
               f"повторную обработку: {ns.base_url}/jobs/{job_id}",
               dedup_key=f"awaiting_llm:{job_id}",
               data={"job_id": job_id, "topic": topic,
                     "job_url": f"{ns.base_url}/jobs/{job_id}"})


def _notify_protocol_ready(job_id: int) -> None:
    ns = NotifyService()
    with get_session() as s:
        job = s.get(Job, job_id)
        proto = s.scalars(select(Protocol).where(Protocol.job_id == job_id)).first()
        topic = job.topic
    audio = f"{ns.base_url}/api/protocols/{proto.id}/audio" if proto else None
    protocol_url = (f"{ns.base_url}/protocols/{proto.id}" if proto
                    else f"{ns.base_url}/jobs/{job_id}")
    ns.enqueue("protocol_ready",
               f"[Mnema] Протокол готов: {topic}",
               f"Встреча: {topic or '(без темы)'}\n"
               f"Протокол: {protocol_url}"
               + (f"\nАудиозапись: {audio}" if audio else ""),
               dedup_key=f"protocol_ready:{job_id}",
               data={"job_id": job_id, "topic": topic,
                     "job_url": f"{ns.base_url}/jobs/{job_id}",
                     "protocol_url": protocol_url,
                     "protocol_id": proto.id if proto else None,
                     "audio_url": audio})


def notify_review_pending(job_id: int, reminder: bool = False) -> bool:
    """Письмо оператору о pending-уточнениях (вход в awaiting_review или
    напоминание до тайм-аута). Дедуп через SessionEvent review_pending /
    review_reminder: maintenance-тик не шлёт повтор каждые 5 минут."""
    event = "review_reminder" if reminder else "review_pending"
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return False
        dup = s.scalars(select(SessionEvent.id).where(
            SessionEvent.job_id == job_id,
            SessionEvent.event == event).limit(1)).first()
        if dup is not None:
            return False
        pending = len(s.scalars(select(ReviewRequest.id).where(
            ReviewRequest.job_id == job_id,
            ReviewRequest.status == "pending")).all())
        if not pending:
            return False
        topic = job.topic or "(без темы)"
        deadline = job.review_deadline
        s.add(SessionEvent(job_id=job_id, event=event,
                           detail=f"pending: {pending}, напоминание={reminder}"))
        s.commit()
    ns = NotifyService()
    url = f"{ns.base_url}/reviews?job_id={job_id}"
    title = ("Напоминание: ждут уточнения голосов" if reminder
             else "Нужно уточнить голоса во встрече")
    # тему и ссылку не дублируем в тексте: «Встреча» и «Задача» показывает
    # таблица полей карточки, ссылка — кнопка «Открыть задачу»
    msg = (f"Ожидают уточнения кластеров: {pending}."
           + (f"\nДедлайн уточнений: "
              f"{deadline.isoformat() if deadline else '—'}"
              if reminder else ""))
    ns.enqueue("alert", f"[Mnema] {title}: {topic}", msg,
               dedup_key=f"review:{job_id}:{event}",
               data={"message": msg, "topic": topic, "job_id": job_id,
                     "job_url": url})
    return True


def register_recording_finished(job_id: int, *, webm_path: str | None,
                                duration_s: float | None,
                                events: list[dict] | None = None) -> None:
    """выполняется перед transition(recording->processing): пиши audio_files + event-log.
    Идемпотентен по kind (salvage может повторить finished после смерти между
    finalize и ответом api) — вклад webm пишется один раз. Уникальный индекс
    (job_id, kind) доводит идемпотентность до уровня БД: параллельные
    POST /finished больше не создают дублей строк (аудит 12.2026)."""
    from sqlalchemy.exc import IntegrityError
    from .validation import EVENT_DETAIL_MAX, EVENT_NAME_MAX, clip_str
    with get_session() as s:
        if webm_path and s.scalars(select(AudioFile).where(
                AudioFile.job_id == job_id, AudioFile.kind == "webm")).first() is None:
            import os as _os
            try:
                s.add(AudioFile(job_id=job_id, kind="webm", path=webm_path,
                                bytes=(_os.path.getsize(webm_path)
                                       if _os.path.exists(webm_path) else None),
                                duration_s=duration_s))
                s.flush()
            except IntegrityError:
                # параллельный /finished уже создал webm-строку — гонка
                # check-then-add закрыта unique-индексом, вторая тише отступает
                s.rollback()
        for e in (events or []):
            s.add(SessionEvent(job_id=job_id,
                               event=clip_str(str(e.get("event", "media")),
                                              EVENT_NAME_MAX,
                                              field="session_event.event"),
                               detail=clip_str(str(e.get("detail", "")),
                                              EVENT_DETAIL_MAX,
                                              field="session_event.detail")))
        s.commit()


def resume_after_reviews(job_id: int) -> bool:
    """Все уточнения закрыты (ответ оператора или тайм-аут) -> возврат в
    processing и запуск LLM-анализа. Возвращает False, если остались pending
    review-request или статус не позволяет возврат в processing."""
    if not review_requests_resolved(job_id):
        return False
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None or job.status != "awaiting_review":
            return False
    transition(job_id, "processing", event="reviews_done")
    from .queue import enqueue_job
    enqueue_job("structure", "mnema.worker.tasks.run_structure", job_id,
                dedupe=True)
    return True


def confirm_end_ttl_hours() -> float | None:
    """Срок жизни ссылки «Завершить запись»; <=0 — без ограничения."""
    try:
        hours = float(settings.get("CONFIRM_END_TTL_HOURS", "48") or 48)
    except ValueError:
        hours = 48.0
    return hours if hours > 0 else None


def confirm_end_is_expired(req: ConfirmEndRequest,
                           now: dt.datetime | None = None) -> bool:
    hours = confirm_end_ttl_hours()
    if hours is None or req.created_ts is None:
        return False
    ts = req.created_ts
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    return now - ts >= dt.timedelta(hours=hours)


def expire_confirm_end_requests() -> int:
    """Maintenance: pending-confirm старше TTL -> expired, чтобы старые
    ссылки из писем не могли остановить запись спустя дни."""
    now = dt.datetime.now(dt.timezone.utc)
    n = 0
    with get_session() as s:
        rows = s.scalars(select(ConfirmEndRequest).where(
            ConfirmEndRequest.status == "pending")).all()
        for req in rows:
            if not confirm_end_is_expired(req, now):
                continue
            req.status = "expired"
            req.responded_ts = now
            s.add(SessionEvent(job_id=req.job_id, event="confirm_end_expired",
                               detail="срок действия ссылки истёк"))
            n += 1
        s.commit()
    return n


def review_timeout_check() -> int:
    """Нет ответов по REVIEW_TIMEOUT_HOURS — публикуем с 'Голос N'."""
    hours = settings.get_int("REVIEW_TIMEOUT_HOURS", 48)
    now = dt.datetime.now(dt.timezone.utc)
    done = 0
    reminders: list[int] = []
    with get_session() as s:
        jobs = s.scalars(select(Job).where(Job.status == "awaiting_review")).all()
        ids = []
        for j in jobs:
            deadline = j.review_deadline
            if deadline is None:
                # Старые/созданные в обход route job'ы не должны висеть в
                # awaiting_review вечно: считаем дедлайн от created_ts.
                created = j.created_ts
                if created is not None and created.tzinfo is None:
                    created = created.replace(tzinfo=dt.timezone.utc)
                deadline = (created or now) + dt.timedelta(hours=hours)
                j.review_deadline = deadline
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=dt.timezone.utc)
            if now >= deadline:
                rr = s.scalars(select(ReviewRequest).where(
                    ReviewRequest.job_id == j.id,
                    ReviewRequest.status == "pending")).all()
                for r in rr:
                    r.status = "timeout"
                    r.answered_ts = now
                    r.answered_by = "timeout"
                j.note = "уточнение по тайм-ауту: публикуем как определено"
                ids.append(j.id)
            else:
                try:
                    rem_h = float(settings.get("REVIEW_REMINDER_HOURS", "6") or 0)
                except ValueError:
                    rem_h = 6.0
                if rem_h > 0 and hours > 0:
                    window = min(rem_h, max(0.0, hours / 2.0))
                    if window > 0 and now >= deadline - dt.timedelta(hours=window):
                        reminders.append(j.id)
        s.commit()
    for jid in reminders:
        try:
            notify_review_pending(jid, reminder=True)
        except Exception:  # noqa: BLE001 — письмо не должно ронять maintenance
            log.exception("review reminder failed for job %s", jid)
    # 5.1: после тайм-аута LLM-анализ всё равно выполняется (незавершённый
    # протокол — не результат); при уточнении "Голос N" имена остаются как есть.
    for jid in ids:
        try:
            if resume_after_reviews(jid):
                done += 1
        except Exception:  # noqa: BLE001 — не роняем maintenance
            log.exception("review timeout resume failed for job %s", jid)
    return done


def review_requests_resolved(job_id: int) -> bool:
    with get_session() as s:
        unresolved = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == job_id,
            ReviewRequest.status == "pending")).first()
        return unresolved is None


def _heartbeat_age_s() -> float | None:
    """Возраст heartbeat web-bot (файл на общем /data); None — файла нет."""
    import os
    from pathlib import Path
    hb = os.environ.get("WEBBOT_HEARTBEAT_FILE", "/data/web-bot.heartbeat")
    try:
        ts = float(Path(hb).read_text().strip())
    except (OSError, ValueError):
        return None
    return max(0.0, dt.datetime.now(dt.timezone.utc).timestamp() - ts / 1000.0)


def stalled_recording_watch() -> int:
    """Watchdog залипших в `recording`: job без новых событий дольше
    STALLED_RECORDING_MIN — означает, что записи больше нет ни в рекордере,
    ни в API (web-bot умер между finalize и POST /finished, /finished не
    дошёл, или recorder молчит при живой странице). Сырые сегменты могут
    лежать в /data/jobs/<id> — ставим job в salvage-очередь web-bot: тот
    пересоберёт их в финальные файлы и сообщит finished (активную в том
    же процессе задачу сам пропустит).

    Вклад 'salvage_requested' пишется в журнал только при успешном enqueue
    (при недоступном redis метку не пишем — таймер тишины не сбросится,
    следующий тик maintenance попробует снова) и перезапуская таймер
    тишины, поскольку следующая попытка возможна не раньше этого же
    порога — без спама каждые 5 минут. Возвращает число поставленных
    salvage."""
    import os
    minutes = settings.get_int("STALLED_RECORDING_MIN", 20)
    now = dt.datetime.now(dt.timezone.utc)
    with get_session() as s:
        ids = [j.id for j in s.scalars(
            select(Job).where(Job.status == "recording"))]
    from . import jobs_launch
    requested = 0
    for jid in ids:
        with get_session() as s:
            job = s.get(Job, jid)
            if job is None or job.status != "recording":
                continue
            last_ev = s.scalars(select(SessionEvent).where(
                SessionEvent.job_id == jid).order_by(SessionEvent.ts.desc())
                .limit(1)).first()
            base = job.started_ts or job.start_at or now
            if base.tzinfo is None:
                base = base.replace(tzinfo=dt.timezone.utc)
            lt = None
            if last_ev is not None:
                lt = last_ev.ts
                if lt.tzinfo is None:
                    lt = lt.replace(tzinfo=dt.timezone.utc)
            quiet_min = (now - (lt or base)).total_seconds() / 60.0
            if quiet_min < minutes:
                continue
            hb_age = _heartbeat_age_s()
            if not jobs_launch.request_salvage(jid, "stalled_recording"):
                continue  # redis недоступен — метку не пишем, таймер не сброс
            s.add(SessionEvent(
                job_id=jid, event="salvage_requested",
                detail=f"watchdog: событий нет {int(quiet_min)} мин; heartbeat "
                       + ("нет данных" if hb_age is None else f"{int(hb_age)} с")))
            s.commit()
            requested += 1
    return requested


def rerun_llm_analysis(job_id: int) -> bool:
    """Ручной перезапуск LLM-анализа (кнопка в WEB): steno.md с итоговыми
    именами спикеров + LLM структурирование. Доступно из done/awaiting_llm.
    Возвращает False, если статус не позволяет перезапуск."""
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            raise KeyError(job_id)
        st = job.status
    if st not in ("done", "awaiting_llm"):
        return False
    transition(job_id, "processing", event="llm_rerun")
    from .queue import enqueue_job
    # dedupe: пендинговая старая попытка того же job'а ждёт своей
    # очереди к LLM — вторую туда же ставить нельзя (держала бы замок дважды)
    enqueue_job("structure", "mnema.worker.tasks.run_structure", job_id,
                dedupe=True)
    return True


# ---------------------------------------------------------------- P1-1: sweeper
CONVEYOR_QUEUES = ("prep", "asr", "speaker", "structure")
# func, которые держат job в конвейере (args[0] == job_id)
CONVEYOR_FUNCS = ("run_orchestrate", "run_asr_text", "run_speaker_id",
                  "run_join", "run_structure", "run_asr_pipeline",
                  "run_phrase_backfill")
# Аудит 12.2026: из FailedJobRegistry рекьюим ТОЛЬКО точки входа. Одиночная
# ветка (run_asr_text/run_speaker_id/run_structure/run_phrase_backfill) без
# брата и join гналась бы с полным re-enqueue run_orchestrate: prep
# пересоздаёт сегменты, и текст упавшей ветки лёг бы не в те строки (или
# молча обрезался бы zip'ом). Для упавших веток sweeper делает полный
# re-enqueue — prep/ветки идемпотентны (HT-2), результат пересоздаётся с нуля.
REQUEUE_ENTRY_FUNCS = ("run_orchestrate", "run_join")
PROCESSING_ENTRY_EVENTS = ("recording_finished", "upload_finished",
                           "reviews_done", "llm_rerun", "status:processing")


def _rq_connection():
    from redis import Redis
    from .queue import redis_url
    r = Redis.from_url(redis_url(), socket_connect_timeout=2)
    r.ping()
    return r


def _job_task_running(r, job_id: int) -> bool:
    """Есть ли живая/ожидающая RQ-задача конвейера для этого job'а
    (queued|deferred|started). Fail-open при сбоях redis.

    DeferredJobRegistry обязателен (аудит 12.2026): run_join с depends_on
    живёт в deferred-реестре до готовности веток — без его сканa sweeper
    считал конвейер пустым и ставил полный run_orchestrate поверх ожидания."""
    from rq import Queue
    from rq.job import Job
    from rq.registry import DeferredJobRegistry, StartedJobRegistry
    for name in CONVEYOR_QUEUES:
        try:
            q = Queue(name, connection=r)
            ids = list(q.get_job_ids())
        except Exception:  # noqa: BLE001
            continue
        try:
            reg = StartedJobRegistry(name, connection=r)
            ids += list(reg.get_job_ids())
        except Exception as e:  # noqa: BLE001
            log.warning("started-registry scan failed (%s): %s", name, e)
        try:
            dreg = DeferredJobRegistry(name, connection=r)
            ids += list(dreg.get_job_ids())
        except Exception as e:  # noqa: BLE001
            log.warning("deferred-registry scan failed (%s): %s", name, e)
        for jid in ids:
            try:
                j = Job.fetch(jid, connection=r)
            except Exception:  # noqa: BLE001
                continue
            if any(f in (j.func_name or "") for f in CONVEYOR_FUNCS) \
                    and list(j.args or [])[:1] == [job_id]:
                return True
    return False


def _failed_job_recent(failed_job, max_age_min: float,
                       now: dt.datetime | None = None) -> bool:
    """Не рекьюить исторические failed-задачи прошлых попыток job'а."""
    ts = (getattr(failed_job, "ended_at", None)
          or getattr(failed_job, "enqueued_at", None))
    if ts is None:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now - ts).total_seconds() <= max_age_min * 60.0


def _requeue_failed(r, job_id: int) -> int:
    """P3-14: FailedJobRegistry никто не читал — упавшие RQ-задачи лежали
    там вечно, а job висел в processing. Находим failed-задачу конвейера по
    job_id и ставим в очередь снова (одна попытка; повторный пад вновь
    попадёт сюда, до лимита перезапусков).

    Берём только задачи не старше PROCESSING_STALL_MIN: RQ хранит failed год,
    и рекью старых run_orchestrate/run_join прошлых попыток запускал бы
    параллельный конвейер поверх текущего. Рекьюим только точки входа
    (REQUEUE_ENTRY_FUNCS): одиночная упавшая ветка без брата гналась бы с
    полным re-enqueue и пересозданием сегментов prep'ом."""
    from rq.job import Job
    from rq.registry import FailedJobRegistry
    try:
        max_age_min = float(settings.get("PROCESSING_STALL_MIN", "120") or 120)
    except ValueError:
        max_age_min = 120.0
    requeued = 0
    for name in CONVEYOR_QUEUES:
        try:
            reg = FailedJobRegistry(name, connection=r)
            ids = list(reg.get_job_ids())
        except Exception:  # noqa: BLE001
            continue
        for jid in ids:
            try:
                j = Job.fetch(jid, connection=r)
            except Exception:  # noqa: BLE001
                reg.remove(jid)  # странно, но: задача исчезла — чистим ref
                continue
            if not _failed_job_recent(j, max_age_min):
                continue
            if any(f in (j.func_name or "") for f in REQUEUE_ENTRY_FUNCS) \
                    and list(j.args or [])[:1] == [job_id]:
                try:
                    reg.requeue(jid)
                    requeued += 1
                except Exception:  # noqa: BLE001
                    log.exception("failed registry: failed to requeue %s", jid)
    return requeued


def stalled_launching_watch() -> int:
    """Watchdog для 'launching': web-bot мог упасть до POST recording —
    job навсегда зависает в активном статусе и блокирует deploy-guard.
    По истечении LAUNCHING_STALL_MIN (30) ставим stop и переводим в failed."""
    try:
        minutes = float(settings.get("LAUNCHING_STALL_MIN", "30") or 30)
    except ValueError:
        minutes = 30.0
    if minutes <= 0:
        return 0
    now = dt.datetime.now(dt.timezone.utc)
    with get_session() as s:
        ids = [j.id for j in s.scalars(
            select(Job).where(Job.status == "launching"))]
    from . import jobs_launch
    n = 0
    for jid in ids:
        with get_session() as s:
            job = s.get(Job, jid)
            if job is None or job.status != "launching":
                continue
            # Аудит 12.2026: база — момент фактической постановки в очередь
            # (событие status:launching пишет _claim_launch_in), а не плановый
            # start_at: после простоя reschedule_missed_jobs переналаживает
            # просроченные встречи внутри окна LAUNCH_MAX_LATE_MIN — относительно
            # старого start_at watchdog убивал бы запуск, ещё не начатый ботом.
            ev_ts = s.scalar(select(SessionEvent.ts).where(
                SessionEvent.job_id == jid,
                SessionEvent.event == "status:launching").order_by(
                SessionEvent.id.desc()).limit(1))
            base = ev_ts or job.created_ts or now
            if base.tzinfo is None:
                base = base.replace(tzinfo=dt.timezone.utc)
            if (now - base).total_seconds() / 60.0 < minutes:
                continue
        try:
            jobs_launch.request_stop(jid, reason="launch_timeout")
        except Exception:  # noqa: BLE001 — stop не критичен для перевода
            pass
        try:
            transition(jid, "failed", fail_reason="launch_timeout",
                       event="launch_stalled",
                       error=f"запуск не подтвердился за {int(minutes)} мин")
            n += 1
        except Exception:  # noqa: BLE001 — статус уже сменился
            pass
    return n


def stalled_processing_watch() -> dict:
    """P1-1: залипшие `processing`. В пути шёл перед ним (web-bot умер —
    см. stalled_recording_watch), но если ASR/Diar/LLM-ежик упал вместе с
    worker-контейнером (OOM, deploy посередине обработки), job висел в
    processing бесконечно: очередь пустая, никто его не тронет.

    Алгоритм (каждый maintenance tick):
      1. job в processing без новых событий дольше PROCESSING_STALL_MIN;
      2. если в FailedJobRegistry есть упавшая задача этого job'а — requeue
         (это воскрешает без потери прогресса веток);
      3. иначе, если в очередях/started ничего нет — полный re-enqueue
         run_orchestrate (prep/VAD/сегм идемпотентны, HT-2);
      4. после MAX_REQUEUES перезапусков — failed (stalled_processing), с
         уведомлением: бессмысленно гонять конвейер, который падает каждый
          раз. Возвращать dict с числами действий."""
    minutes = settings.get_int("PROCESSING_STALL_MIN", 120)
    max_requeues = settings.get_int("PROCESSING_MAX_REQUEUES", 3)
    now = dt.datetime.now(dt.timezone.utc)
    out = {"requeued_failed": 0, "requeued_full": 0, "failed": 0}
    with get_session() as s:
        ids = [j.id for j in s.scalars(
            select(Job).where(Job.status == "processing"))]
    if not ids:
        return out
    try:
        r = _rq_connection()
    except Exception:  # noqa: BLE001 — redis нет: проверять нечем, ждём тик
        return out
    from .queue import enqueue_job, get_queue
    _, mode = get_queue("prep")
    if mode != "rq":
        return out
    actions: list[tuple[int, str]] = []  # (job_id, "fail"|"failed"|"full")
    for jid in ids:
        with get_session() as s:
            job = s.get(Job, jid)
            if job is None or job.status != "processing":
                continue
            last_ev = s.scalars(select(SessionEvent).where(
                SessionEvent.job_id == jid).order_by(
                SessionEvent.ts.desc()).limit(1)).first()
            lt = last_ev.ts if last_ev is not None else None
            if lt is not None and lt.tzinfo is None:
                lt = lt.replace(tzinfo=dt.timezone.utc)
            quiet_min = (now - lt).total_seconds() / 60.0 if lt else None
            if quiet_min is not None and quiet_min < minutes:
                continue
            entry_id = s.scalars(select(SessionEvent.id).where(
                SessionEvent.job_id == jid,
                SessionEvent.event.in_(PROCESSING_ENTRY_EVENTS)).order_by(
                SessionEvent.id.desc()).limit(1)).first()
            n_sweeps = len(s.scalars(select(SessionEvent.id).where(
                SessionEvent.job_id == jid,
                SessionEvent.event.in_(("processing_requeued_failed",
                                        "processing_requeued_full")),
                SessionEvent.id > (entry_id or 0))).all())
        if _job_task_running(r, jid):
            continue  # конвейер жив (долгий ASR/LLM) — не вмешиваемся
        if n_sweeps >= max_requeues:
            actions.append((jid, "fail"))
            continue
        if _requeue_failed(r, jid):
            actions.append((jid, "failed"))
            continue
        actions.append((jid, "full"))
    # действия с переходами — вне читающей сессии
    # (transition открывает свою; SQLite не любит overlapping транзакции)
    for jid, kind in actions:
        if kind == "fail":
            try:
                transition(jid, "failed", fail_reason="stalled_processing",
                           error="обработка зависла: перепостановки не помогли",
                           event="processing_swept_out")
                out["failed"] += 1
            except (ValueError, TransitionRace):
                pass  # параллельный writer уже завершил — отступаем
            continue
        if kind == "failed":
            event, detail = ("processing_requeued_failed",
                             "sweeper: упавшая RQ-задача поднята в очередь")
            out["requeued_failed"] += 1
        else:
            enq = enqueue_job("prep", "mnema.worker.tasks.run_orchestrate",
                              jid, dedupe=True)
            if enq is None:
                # redis моргнул: полная перепостановка НЕ состоялась —
                # не пишем событие и не засчитываем sweep (иначе 3 фантомных
                # прохода при недоступной очереди уронили бы job в
                # failed(stalled_processing) без единой реальной постановки);
                # следующий тик попробует снова
                continue
            event, detail = ("processing_requeued_full",
                             "sweeper: конвейер пуст, полный re-enqueue")
            out["requeued_full"] += 1
        with get_session() as s:
            s.add(SessionEvent(job_id=jid, event=event, detail=detail))
            s.commit()
    return out


TERMINAL_JOB_STATUSES = ("done", "failed", "cancelled")


def _delete_terminal_job(job_id: int, cutoff: dt.datetime) -> bool:
    """Атомарно удалить терминальный job и его зависимые строки.

    Условный DELETE ... WHERE status IN (...) AND created_ts < cutoff закрывает
    гонку с реанимацией (done→processing): если job успели вернуть в работу,
    rowcount=0, транзакция откатывается и файлы не трогаются.
    """
    from sqlalchemy import delete
    from .models import (AudioFile, ConfirmEndRequest, PendingCommand,
                         Protocol, ReviewRequest, Segment, Upload)
    tables = (AudioFile, Protocol, Upload, Segment, SessionEvent,
              ReviewRequest, ConfirmEndRequest, PendingCommand)
    with get_session() as s:
        for coll in tables:
            s.execute(delete(coll).where(coll.job_id == job_id))
        res = s.execute(delete(Job).where(
            Job.id == job_id, Job.status.in_(TERMINAL_JOB_STATUSES),
            Job.created_ts < cutoff))
        if res.rowcount == 0:
            s.rollback()
            return False
        s.commit()
    return True


def _notify_retention_export_unsafe(d) -> None:
    """Alert о небезопасной цели выгрузки (не чаще раза в 6 ч).

    Retention не должен падать из-за уведомления: любые ошибки глотаются
    (fail-closed уже сработал — job'ы не удалены)."""
    try:
        dedup = "retention_export_unsafe"
        now = dt.datetime.now(dt.timezone.utc)
        with get_session() as s:
            prev = s.scalars(select(Notification).where(
                Notification.dedup_key == dedup).order_by(
                    Notification.created_ts.desc())).first()
            if prev is not None and prev.created_ts is not None:
                ts = prev.created_ts
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=dt.timezone.utc)
                if (now - ts) < dt.timedelta(hours=6):
                    return
        NotifyService().enqueue(
            kind="job_export_failed",
            dedup_key=dedup,
            subject="[Mnema] Retention приостановлен: цель выгрузки небезопасна",
            body=(f"EXPORT_DIR={d} задан, но цель выгрузки недоступна или не "
                  "подтверждена маркером .mnema-export.\n"
                  "Удаление старых записей остановлено, чтобы не потерять "
                  "невыгруженные аудио и протоколы.\n"
                  "Проверьте CIFS-маунт самба-шары (/export) и права "
                  "uid=10001,gid=10001."),
            data={"message": ("Retention приостановлен: цель выгрузки "
                              "небезопасна, старые записи не удаляются. "
                              "Проверьте CIFS-маунт /export.")})
    except Exception:  # noqa: BLE001 — alert не должен ронять maintenance
        log.exception("retention: alert о небезопасной цели выгрузки не отправлен")


def retention_purge() -> int:
    """P2-6: RETENTION_DAYS — чистка терминальных job'ов старше N дней.
    0 = выключено. Пак 50 за tick. Родители split пропускаются (FK whole).

    Файлы удаляются только после успешного атомарного DELETE; job,
    реанимированный между выборкой и удалением, остаётся целым. Если
    EXPORT_DIR задан, удаление — только когда цель выгрузки подтверждена
    (export_target_safe) и на ней лежат ВСЕ артефакты job'а; иначе ничего не
    удаляется (fail-closed, необратимая потеря аудио/протоколов)."""
    import shutil
    from pathlib import Path
    from .models import (AudioFile, ConfirmEndRequest, Notification,
                         PendingCommand, Protocol, ReviewRequest, Segment,
                         SessionHealth, Upload)
    days = int(settings.get("RETENTION_DAYS", "180") or 0)
    if days <= 0:
        return 0
    from .export import export_dir, export_target_safe
    share = export_dir()
    if share is not None and not export_target_safe():
        # EXPORT_DIR задан, но каталог пропал/read-only или маунт подменён
        # локальным каталогом без маркера: выгрузка не подтверждена.
        log.error("retention: EXPORT_DIR %s задан, но цель выгрузки "
                  "небезопасна — удаление старых job'ов отложено", share)
        _notify_retention_export_unsafe(share)
        return 0
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    purged = 0
    with get_session() as s:
        ids = list(s.scalars(select(Job.id).where(
            Job.status.in_(TERMINAL_JOB_STATUSES),
            Job.created_ts < cutoff).limit(50)))
    for jid in ids:
        with get_session() as s:
            j = s.get(Job, jid)
            if j is None or j.status not in TERMINAL_JOB_STATUSES:
                continue
            has_child = s.scalars(select(Job).where(
                Job.parent_job_id == jid).limit(1)).first()
            if has_child is not None:
                continue
            if share is not None:
                try:
                    from .export import export_complete_for_retention
                    proto = s.scalars(select(Protocol).where(
                        Protocol.job_id == jid)).first()
                    if not export_complete_for_retention(j, proto):
                        continue
                except Exception as e:  # noqa: BLE001 — fail-closed
                    log.warning("retention: проверка выгрузки job %s не "
                                "удалась (%s) — удаление пропущено", jid, e)
                    continue
            # pwd-ссылка собираётся ДО удаления строки job: иначе пароль
            # встречи остаётся в secrets-store навсегда (ср. delete_job,
            # который вызывает delete_pwd)
            pwd_ref = j.pwd_ref
            paths: list[str] = []
            for a in s.scalars(select(AudioFile).where(AudioFile.job_id == jid)):
                if a.path:
                    paths.append(a.path)
            for p in s.scalars(select(Protocol).where(Protocol.job_id == jid)):
                paths.extend(x for x in (p.md_path, p.docx_path,
                                          p.steno_md_path) if x)
            for up in s.scalars(select(Upload).where(Upload.job_id == jid)):
                if up.path:
                    paths.append(up.path)
            from .paths import data_dir
            job_dir_path = data_dir() / "jobs" / str(jid)
        if not _delete_terminal_job(jid, cutoff):
            continue
        from .secrets_store import delete_pwd
        try:
            delete_pwd(pwd_ref)  # null/empty — no-op внутри
        except Exception:  # noqa: BLE001 — чистка секрета best-effort,
            pass           # как unlink файлов: purge не роняем
        for path in paths:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        try:
            shutil.rmtree(job_dir_path, ignore_errors=True)
        except OSError:
            pass
        purged += 1
    with get_session() as s:
        # Не только job'ы: журнал писем, health-cron и fallback-команды
        # живут в отдельных таблицах и раньше росли вечно.
        for n in s.scalars(select(Notification).where(
                Notification.created_ts < cutoff,
                Notification.status.in_(("sent", "error", "suppressed",
                                         "digest")))).all():
            s.delete(n)
        for h in s.scalars(select(SessionHealth).where(
                SessionHealth.checked_ts < cutoff)).all():
            s.delete(h)
        for pc in s.scalars(select(PendingCommand).where(
                PendingCommand.created_ts < cutoff,
                PendingCommand.status.in_(("pushed", "expired")))).all():
            s.delete(pc)
        for ce in s.scalars(select(ConfirmEndRequest).where(
                ConfirmEndRequest.created_ts < cutoff,
                ConfirmEndRequest.status.in_(("confirmed", "cancelled",
                                              "expired")))).all():
            s.delete(ce)
        s.commit()
    if purged:
        log.info("retention: deleted jobs older than %s days: %s", days, purged)
    return purged
