"""REST встреч (/api/jobs*): CRUD, статусы web-bot, finished/leave, alert."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..core.db import get_session
from ..core.jobs_api import cancel_job, create_job
from ..core.models import AudioFile, Job, SessionEvent
from ..core.notify import NotifyService, safe_screenshot_path
from ..core.pipeline import TransitionRace, transition
from ..core.secrets_store import get_pwd
from ..core.validation import (DEDUP_KEY_MAX, EVENT_DETAIL_MAX, EVENT_NAME_MAX,
                               FAIL_REASON_MAX, JOB_ERROR_MAX, PWD_MAX,
                               clip_str)
from ..core import vnc as vnc_svc
from .common import actor_name as _actor_name
from .common import email_vnc_url as _email_vnc_url
from .common import vnc_payload as _vnc_payload
from .media import safe_job_audio_path as _safe_job_audio_path

router = APIRouter()

class JobIn(BaseModel):
    meeting_link: str | None = None
    meeting_id: str | None = None
    pwd: str | None = Field(default=None, max_length=PWD_MAX)
    topic: str | None = None
    start_at: dt.datetime | None = None
    duration_max_min: int | None = None


ACTIVE_JOB_STATUSES = ("launching", "recording", "uploading", "processing")


def _job_summary(j: Job) -> dict:
    return {
        "id": j.id, "zoom_meeting_id": j.zoom_meeting_id, "topic": j.topic,
        "start_at": j.start_at, "status": j.status, "fail_reason": j.fail_reason,
        "started_ts": j.started_ts, "ended_ts": j.ended_ts,
    }


@router.get("/api/jobs")
def api_jobs(status: str | None = None, limit: int = 200, offset: int = 0):
    limit = max(1, min(int(limit or 200), 1000))
    offset = max(0, int(offset or 0))
    with get_session() as s:
        q = (select(Job).order_by(Job.start_at.desc())
             .offset(offset).limit(limit))
        if status:
            q = q.where(Job.status == status)
        jobs = s.scalars(q).all()
        return [_job_summary(j) for j in jobs]


@router.get("/api/jobs/active")
def api_active_jobs():
    """Все активные job'ы без лимита 200 — для deploy-guard и мониторинга.

    Общий /api/jobs ограничен 200 последними по start_at; при большом архиве
    живая запись могла не попасть в ответ, и --force-recreate убивал её.
    """
    with get_session() as s:
        jobs = s.scalars(select(Job).where(
            Job.status.in_(ACTIVE_JOB_STATUSES)).order_by(Job.id)).all()
        return [_job_summary(j) for j in jobs]


@router.post("/api/jobs")
def api_create_job(body: JobIn, request: Request):
    try:
        job = create_job(meeting_link=body.meeting_link, meeting_id=body.meeting_id,
                         pwd=body.pwd, topic=body.topic or "",
                         start_at=body.start_at,
                         duration_max_min=body.duration_max_min,
                         created_by=_actor_name(request))
    except ValueError as e:
        # валидация create_job (нет ссылки/UID, end_at <= start_at и т.п.) —
        # ошибка клиента, а не 500
        raise HTTPException(400, str(e))
    return {"id": job.id, "status": job.status}


@router.delete("/api/jobs/{jid}")
def api_cancel_job(jid: int):
    try:
        job = cancel_job(jid)
    except (ValueError, TransitionRace) as e:
        # гонка с параллельным переходом (например, встреча успела стать done
        # между чтением и transition): недопустимый переход — 409 как в
        # /status, а не 500 (аудит 12.2026); TransitionRace — статус менялся
        # всё время условного UPDATE; KeyError — встречу удалили
        raise HTTPException(409, str(e)) from e
    except KeyError:
        raise HTTPException(404)
    if job is None:
        raise HTTPException(404)
    return {"id": job.id, "status": job.status}


@router.get("/api/jobs/{jid}")
def api_job(jid: int):
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        events = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid).order_by(SessionEvent.ts)).all()
        audio = s.scalars(select(AudioFile).where(AudioFile.job_id == jid)).all()
        child_ids = s.scalars(select(Job.id).where(
            Job.parent_job_id == jid).order_by(Job.id)).all()
        return {
            "id": job.id, "zoom_meeting_id": job.zoom_meeting_id, "topic": job.topic,
            "status": job.status, "error": job.error, "fail_reason": job.fail_reason,
            "start_at": job.start_at, "started_ts": job.started_ts,
            "ended_ts": job.ended_ts, "note": job.note,
            "parent_job_id": job.parent_job_id, "child_job_ids": list(child_ids),
            "split": job.split_json,
            "attendees": job.attendees_json,
            "events": [{"ts": e.ts, "event": e.event, "detail": e.detail} for e in events],
            "audio": [{"kind": a.kind, "duration_s": a.duration_s, "bytes": a.bytes} for a in audio],
        }


@router.get("/api/jobs/{jid}/join-info")
def api_join_info(jid: int):
    """Внутренний endpoint для web-bot: meeting_id + pwd (из secrets store).
    В сетевом периметре (HT-3); pwd туда не пишется в public API.

    Если у job нет своего пароля, пробуем сохранённый пресет по самой встрече
    (число/ссылка/PMN ``/my/<name>``): возвращаем подготовленную ссылку
    пресета вместе с паролем, чтобы бот не упирался в экран кода доступа.
    job при этом не меняется."""
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        meeting_id = job.zoom_meeting_id
        join_link = job.join_link
        pwd = get_pwd(job.pwd_ref)
        start_at = job.start_at
        end_at = job.end_at
        duration_max_min = job.duration_max_min
    if not pwd:
        from ..core.preset_match import preset_join_for_meeting
        matched = preset_join_for_meeting(meeting_id, join_link)
        if matched is not None:
            join_link, pwd, _title = matched
    from ..core.room_hold import next_room_meeting
    nxt = next_room_meeting(jid)
    return {"meeting_id": meeting_id, "pwd": pwd, "join_link": join_link,
            "start_at": start_at, "end_at": end_at,
            "duration_max_min": duration_max_min,
            "next_room_start_at": nxt["start_at"] if nxt else None}


# внутренние события от web-bot (event-log + статусы)
class EventIn(BaseModel):
    event: str
    detail: str | None = None


class StatusIn(BaseModel):
    status: str
    fail_reason: str | None = None
    error: str | None = None
    attempts: int | None = None
    screenshot_path: str | None = None


@router.post("/api/jobs/{jid}/events")
def api_job_event(jid: int, body: EventIn):
    # web-bot шлёт произвольный текст в detail: обрезаем на входе, иначе клиент
    # заливает мегабайты в журнал/SQLite и раздувает ответы карточки встречи.
    event = clip_str((body.event or "").strip(), EVENT_NAME_MAX,
                     field="session_event.event")
    if not event:
        raise HTTPException(400, "event is required")
    detail = clip_str(body.detail, EVENT_DETAIL_MAX,
                      field="session_event.detail")
    with get_session() as s:
        if s.get(Job, jid) is None:
            raise HTTPException(404)
        s.add(SessionEvent(job_id=jid, event=event, detail=detail))
        s.commit()
    return {"ok": True}


@router.post("/api/jobs/{jid}/status")
def api_job_status(jid: int, body: StatusIn):
    # attempts применяется тем же условным UPDATE, что и статус: недопустимый
    # переход не должен оставлять побочную запись.
    with get_session() as s:
        j = s.get(Job, jid)
        if j is None:
            raise HTTPException(404)
        if j.status == body.status:
            return {"ok": True, "status": body.status, "already": True}
    from ..core.pipeline import TransitionRace
    try:
        # fail_reason/error приходят из web-bot произвольными: clip до лимитов
        # колонок (String(64)) — иначе на Postgres DataError/500 ровно в
        # переходе в failed, а SQLite молча хранит мегабайты (аудит 12.2026)
        transition(jid, body.status,
                   fail_reason=clip_str(body.fail_reason, FAIL_REASON_MAX,
                                        field="job.fail_reason"),
                   error=clip_str(body.error, JOB_ERROR_MAX, field="job.error"),
                   event=f"status:{body.status}",
                   screenshot_path=safe_screenshot_path(body.screenshot_path),
                   attempts=body.attempts)
    except TransitionRace as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))
    except KeyError:
        raise HTTPException(404)
    if body.status == "failed":
        # Письмо о сбое не должно ждать 5-минутный maintenance: оператору
        # важно получить его сразу, пока контекст встречи ещё свежий.
        from ..core.notify import NotifyService
        NotifyService().dispatch_pending_async(limit=5)
        # Неудачный вход (не room_busy) означает, что бот в сессию не попал и
        # комнату не занимает. Пока этот launch ждал входа, могла погаситься
        # room_busy следующая встреча той же комнаты — возвращаем её в запуск
        # (узкое окно: каскад перезапусков не должен уходить в старые слоты).
        if (body.fail_reason or "") != "room_busy":
            try:
                from ..core.room_hold import relaunch_room_busy_after_finished
                relaunched = relaunch_room_busy_after_finished(
                    jid, end_reason=body.fail_reason)
                if relaunched is not None:
                    import logging
                    logging.getLogger(__name__).info(
                        "failed #%s (%s): relaunched room_busy job #%s",
                        jid, body.fail_reason, relaunched)
            except Exception:  # noqa: BLE001 — статус уже записан
                import logging
                logging.getLogger(__name__).exception(
                    "failed #%s: room_busy relaunch failed", jid)
    return {"ok": True, "status": body.status}


class FinishedIn(BaseModel):
    webm_path: str | None = None
    wav_path: str | None = None
    mp3_path: str | None = None
    duration_s: float | None = None
    sizes: dict[str, int] | None = None
    end_reason: str | None = None




@router.post("/api/jobs/{jid}/finished")
def api_job_finished(jid: int, body: FinishedIn):
    """web-bot сообщает о завершении записи: audio_files + processing.
    Идемпотентен: повторный finished (retry по сети, salvage убитого web-bot)
    не даёт 409 — пишем файлы (dedup по kind). Из failed (salvage
    упавшей задачи, данные на диске) возвращаем задачу в processing;
    из остальных статусов (done/cancelled/...) — просто ok без transition."""
    from ..core.pipeline import register_recording_finished
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        recoverable = job.status == "failed"
        already = job.status not in ("recording", "launching", "scheduled",
                                     "failed")
        status_at_read = job.status
    if already and status_at_read not in ("processing", "cancelled"):
        # Для done/awaiting_* повторный finished — no-op: не пишем AudioFile
        # и не трогаем пути, запись уже обработана.
        return {"ok": True, "already": True}
    # cancelled: встречу отменили во время записи, но finished от web-bot
    # уже в пути (или это salvage) — аудио на диске есть. Регистрируем его
    # (UNIQUE (job_id, kind) делает повтор идемпотентным), иначе файл
    # остаётся сиротой без строки audio_files до самого retention
    # (аудит 12.2026). Переходов не делаем: cancelled терминален.
    webm_path = _safe_job_audio_path(body.webm_path, jid)
    wav_path = _safe_job_audio_path(body.wav_path, jid)
    mp3_path = _safe_job_audio_path(body.mp3_path, jid)
    register_recording_finished(jid, webm_path=webm_path, duration_s=body.duration_s)
    sizes = body.sizes or {}

    def _add(kind: str, path: str | None) -> None:
        if not path:
            return
        from sqlalchemy.exc import IntegrityError
        with get_session() as s:
            exists = s.scalars(select(AudioFile).where(
                AudioFile.job_id == jid, AudioFile.kind == kind)).first()
            if exists is None:
                try:
                    s.add(AudioFile(job_id=jid, kind=kind, path=path,
                                    bytes=sizes.get(kind),
                                    duration_s=body.duration_s))
                    s.commit()
                except IntegrityError:
                    # гонка параллельного finished: unique (job_id, kind)
                    # не даёт дубля — вторая вставка тихо отступает
                    s.rollback()
    _add("wav", wav_path)
    _add("mp3", mp3_path)
    from ..core.queue import enqueue_job
    if already:
        # Повторный finished после сетевого таймаута: если job уже processing,
        # но первая постановка не удалась (redis), dedupe-постановка даст
        # конвейеру шанс без ожидания 120-минутного sweeper'а.
        if status_at_read == "processing":
            # dedupe_started: конвейер мог уже взять первую задачу в работу
            # (потерян только HTTP-ответ), второй run_orchestrate не нужен.
            enqueue_job("prep", "mnema.worker.tasks.run_orchestrate", jid,
                        dedupe=True, dedupe_started=True)
        return {"ok": True, "already": True}
    from ..core.pipeline import TransitionRace
    try:
        transition(jid, "processing", event="recording_finished")
    except (TransitionRace, ValueError):
        # параллельный writer (cancel/finished retry) уже сменил status —
        # это не 500, а штатное "уже не recording". ValueError — переход
        # стал недопустимым между нашим чтением и UPDATE (напр. cancel).
        # Аудио выше уже зарегистрировано: если job был failed (recoverable),
        # событие восстановления не теряем — иначе журнал молчит о том,
        # что данные на диске, хотя AudioFile-строка есть (аудит 12.2026).
        if recoverable:
            with get_session() as s:
                s.add(SessionEvent(job_id=jid, event="recording_recovered",
                                   detail="finished после failed — данные на "
                                          "диске зарегистрированы, но статус "
                                          "сменил параллельный writer"))
                s.commit()
        return {"ok": True, "already": True}
    if recoverable:
        with get_session() as s:
            s.add(SessionEvent(job_id=jid, event="recording_recovered",
                               detail="finished после failed — данные на диске, "
                                      "возвращена в processing"))
            s.commit()
    try:
        from ..core.room_hold import relaunch_room_busy_after_finished
        relaunched = relaunch_room_busy_after_finished(
            jid, end_reason=body.end_reason, include_stale=True)
        if relaunched is not None:
            import logging
            logging.getLogger(__name__).info(
                "finished #%s: relaunched room_busy job #%s",
                jid, relaunched)
    except Exception:  # noqa: BLE001 — finished не должен падать из-за retry
        import logging
        logging.getLogger(__name__).exception(
            "finished #%s: room_busy relaunch failed", jid)
    queued = enqueue_job("prep", "mnema.worker.tasks.run_orchestrate", jid,
                         dedupe=True, dedupe_started=True)
    if queued is None:
        with get_session() as s:
            s.add(SessionEvent(job_id=jid, event="queue_unavailable",
                               detail="finished: очередь недоступна, "
                                      "конвейер поднимет sweeper"))
            s.commit()
    return {"ok": True}


@router.post("/api/jobs/{jid}/leave")
def api_job_leave(jid: int):
    """Ручное завершение встречи: web-bot выходит из созвона (кнопка в WEB).
    Запись корректно завершается и уходит в processing (recording) /
    отменяется (launching, если бот ещё не вошёл)."""
    from ..core.jobs_launch import request_stop
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        if job.status not in ("launching", "recording"):
            raise HTTPException(409, f"выход невозможен для статуса: {job.status}")
        s.add(SessionEvent(job_id=jid, event="leave_requested",
                           detail="ручное завершение оператором"))
        s.commit()
        status = job.status
    stop_queued = request_stop(jid, reason="manual_leave")
    return {"ok": True, "status": status, "stop_queued": stop_queued}


class AlertIn(BaseModel):
    subject: str
    body: str
    dedup_key: str | None = "alert"
    job_id: int | None = None


# Аудит 12.2026: ручка внутренняя (web-bot), но при незаданном
# INTERNAL_API_TOKEN доступна любому валидному API-токену; без потолка
# body (до MAX_REQUEST_MB) раздуло бы БД и письмо. Тема клипается
# clip_str до лимита колонки, body — константой.
ALERT_BODY_MAX = 64 * 1024


@router.post("/api/alert")
def api_alert(body: AlertIn, request: Request):
    """Внутренний сигнал от web-bot (напр. reCAPTCHA, §12) -> e-mail.
    С job_id пишем тему/ссылку на задачу + кликабельную noVNC-ссылку,
    если экранная сессия встречи ещё жива (нужно вмешательство)."""
    from ..core.validation import clip_str
    subject = clip_str(body.subject, 200, field="subject") or ""
    alert_body = body.body[:ALERT_BODY_MAX]
    data: dict = {"message": alert_body}
    ns = NotifyService()
    # Не даём внешнему dedup_key совпасть с confirm_end/protocol_ready:
    # иначе /api/alert мог бы заглушить чужое pending-письмо. Клип до лимита
    # колонки (String(255)) — на Postgres длинный ключ дал бы DataError/500.
    dedup = clip_str(
        f"alert:{body.job_id or 'global'}:{body.dedup_key or 'alert'}",
        DEDUP_KEY_MAX, field="notification.dedup_key")
    if body.job_id is not None:
        with get_session() as s:
            j = s.get(Job, body.job_id)
            if j is not None:
                data["job_id"] = j.id
                data["topic"] = j.topic
        data["job_url"] = f"{ns.base_url}/jobs/{body.job_id}"
        vnc_url = _email_vnc_url(ns.base_url,
                                 vnc_svc.get_for_job(body.job_id))
        if vnc_url:
            data["vnc_url"] = vnc_url
    n = ns.enqueue("alert",
                   f"[Mnema] {subject}", alert_body,
                   dedup_key=dedup,
                   data=data)
    ns.dispatch_pending_async(limit=5)  # P2-9: SMTP вне HTTP
    return {"queued": n.id if n else None}

