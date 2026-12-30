"""Веб-интерфейс: страницы и формы оператора."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select

from ..core.capabilities import capability_status
from ..core.db import get_session
from ..core.jobs_api import (JobBusy, cancel_job, create_job, delete_job,
                             rename_job, update_job)
from ..core.models import (AudioFile, Job, Notification, PresetLink, Protocol,
                           ReviewRequest, Segment, SessionEvent, SessionHealth,
                           Upload, VoiceProfile)
from ..core.pipeline import TransitionRace
from ..core.presets_api import add_preset, delete_preset, get_preset_join, list_presets
from ..core.scheduler import import_ics
from ..core.tz import local_to_utc, to_local
from ..core.zoom_link import link_valid
from ..core import uploads as uploads_svc
from ..core import vnc as vnc_svc
from .common import actor_name as _actor_name
from .common import templates, vnc_payload as _vnc_payload
from .jobs import api_job_leave
from .vnc import api_job_vnc

router = APIRouter()


def _mail_health(m: dict) -> dict:
    """Фактический статус почты для бейджа: берём самый свежий сигнал —
    ручную проверку подключения или последний опрос ящика."""
    if not m.get("configured"):
        return {"state": "not_configured", "label": "Не настроено",
                "detail": None}

    def _dt(value):
        try:
            return dt.datetime.fromisoformat(str(value)) if value else None
        except (TypeError, ValueError):
            return None

    last_poll = _dt(m.get("last_check_ts"))
    last_test = _dt(m.get("last_test_ts"))
    try:
        test_wins = last_test is not None and (
            last_poll is None or last_test >= last_poll)
    except TypeError:  # naive/aware из старого файла — считаем последнюю ручную
        test_wins = last_test is not None
    if test_wins:
        ok, detail = m.get("last_test_ok"), m.get("last_test_detail")
    elif last_poll is not None:
        ok, detail = m.get("last_ok"), m.get("last_error")
    else:
        ok, detail = None, None
    if ok is True:
        return {"state": "done", "label": "Работает", "detail": None}
    if ok is False:
        return {"state": "failed", "label": "Не отвечает",
                "detail": detail or None}
    return {"state": "pending", "label": "Не проверено", "detail": None}


@router.get("/", response_class=HTMLResponse)
def web_dashboard(request: Request):
    caps = capability_status(probe=False)
    from ..core.session_health import drain_results
    drain_results()
    with get_session() as s:
        active = s.scalars(select(Job).where(
            Job.status.in_(("scheduled", "launching", "recording", "processing",
                            "uploading"))
        ).order_by(Job.id).limit(20)).all()
        recent_failed = s.scalars(select(Job).where(
            Job.status == "failed").order_by(Job.ended_ts.desc()).limit(10)).all()
        h = s.scalars(select(SessionHealth).order_by(SessionHealth.checked_ts.desc())).first()
    queue_ok = _queue_ok()
    setup = vnc_svc.get_setup()
    if setup:
        setup["url"] = _vnc_payload(request, setup)
    vnc_jobs: dict[int, dict] = {}
    for key, sess in vnc_svc.read_sessions().items():
        if key.startswith("job-") and sess.get("job_id") is not None:
            sess["url"] = _vnc_payload(request, sess)
            vnc_jobs[int(sess["job_id"])] = sess
    from ..core.stages import running_stage_title
    job_stage = {}
    for j in active:
        if j.status == "processing":
            t = running_stage_title(j.id)
            if t:
                job_stage[j.id] = t
    from ..core.mail_sync import status as mail_status
    mail_state = mail_status()
    return templates.TemplateResponse(request, "dashboard.html", {
        "request": request, "caps": caps, "active": active,
        "recent_failed": recent_failed, "zoom_health": h, "queue_ok": queue_ok,
        "vnc_setup": setup, "vnc_jobs": vnc_jobs, "job_stage": job_stage,
        "mail_state": mail_state, "mail_health": _mail_health(mail_state),
        "job_status_counts": _status_counts()})


def _queue_ok() -> bool:
    try:
        from redis import Redis
        from ..core.queue import redis_url
        Redis.from_url(redis_url(), socket_connect_timeout=1).ping()
        return True
    except Exception:
        return False


def _status_counts() -> dict:
    from sqlalchemy import func
    with get_session() as s:
        rows = s.execute(select(Job.status, func.count()).group_by(Job.status)).all()
        return dict(rows)


@router.get("/status", response_class=HTMLResponse)
def web_status(request: Request):
    """Стилизованная страница состояния системы (рядом с машинным /health)."""
    from .health import snapshot
    from ..core.mail_sync import status as mail_status
    snap = snapshot()
    snap["mail_health"] = _mail_health(mail_status())
    return templates.TemplateResponse(request, "system_status.html", {
        "request": request, "h": snap})


@router.get("/schedule", response_class=HTMLResponse)
def web_schedule(request: Request, day: str | None = None,
                 week: str | None = None):
    """Работа → Расписание: полоска встреч выбранного дня + недельная сетка.

    `?day=YYYY-MM-DD` — выбранный день; неделя всегда берётся от него (день
    приоритетнее `?week`). `?week=YYYY-MM-DD` без `?day` даёт понедельник этой
    недели; сам параметр приводится к понедельнику. Битые даты и даты дальше
    ±370 дней откатываются к сегодня.
    """
    from ..core.schedule import (build_view, fetch_week, resolve_range,
                                 today_local)
    today = today_local()
    selected, monday = resolve_range(day, week, today)
    items = fetch_week(monday)
    view = build_view(items, selected, monday, today)
    # стартовая позиция красной линии «сейчас» (JS двигает её дальше сам)
    now_l = to_local(dt.datetime.now(dt.timezone.utc))
    view["now_min"] = now_l.hour * 60 + now_l.minute
    return templates.TemplateResponse(request, "schedule.html", {
        "request": request, "view": view})


@router.get("/jobs", response_class=HTMLResponse)
def web_jobs(request: Request, status: str | None = None, error: str | None = None):
    with get_session() as s:
        q = select(Job).order_by(Job.id.desc()).limit(200)
        if status:
            q = q.where(Job.status == status)
        jobs = s.scalars(q).all()
    error_text = {"link": "Некорректная ссылка Zoom: нужна ссылка вида "
                          "https://us06web.zoom.us/j/123456789?pwd=... или ID встречи (9–11 цифр)",
                  "date": "Некорректная дата начала",
                  "preset": "Предопределённая ссылка не найдена",
                  "end_before_start": "Время окончания должно быть позже времени начала"}.get(error or "", None)
    return templates.TemplateResponse(request, "jobs.html", {
        "request": request, "jobs": jobs, "status_filter": status,
        "presets": list_presets(),
        "error_text": error_text})


@router.post("/presets/add")
async def web_preset_add(request: Request):
    form = await request.form()
    try:
        # add_preset — БД+secrets: синхронный код держим вне event loop,
        # иначе он блокирует все htmx-опросы панели на время записи
        await run_in_threadpool(
            add_preset, title=str(form.get("title", "")),
            meeting_link=str(form.get("meeting_link", "")),
            pwd=str(form.get("pwd", "")).strip() or None)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return RedirectResponse("/jobs", status_code=303)


@router.post("/presets/{pid}/delete")
def web_preset_delete(pid: int):
    if not delete_preset(pid):
        raise HTTPException(404)
    return HTMLResponse("ok")


class WebJobForm(BaseModel):
    meeting_link: str
    topic: str | None = None
    start_at: str | None = None  # ISO или пустой=для нецентрального


@router.post("/jobs/create")
async def web_job_create(request: Request):
    form = await request.form()
    preset_id = str(form.get("preset_id", "")).strip()
    link = str(form.get("meeting_link", "")).strip()
    pwd: str | None = None
    if preset_id:
        # applyPreset() заполняет meeting_link ссылкой пресета (readonly), а
        # пароль в полях формы нет: пресет важнее скопированной ссылки.
        # Условие "and not link" раньше его пропускало -> job без pwd_ref,
        # бот упирался в экран пинкода (встреча 56).
        try:
            preset = await run_in_threadpool(get_preset_join, int(preset_id))
        except ValueError:
            return RedirectResponse("/jobs?error=preset", status_code=303)
        if preset is None:
            return RedirectResponse("/jobs?error=preset", status_code=303)
        link, pwd = preset
    topic = str(form.get("topic", "")).strip()
    start_raw = form.get("start_at", "")
    start_now = str(form.get("start_now", "")).lower() in ("1", "true", "on") \
        or form.get("mode") == "start_now"
    if not link_valid(link):
        return RedirectResponse("/jobs?error=link", status_code=303)
    start_at = None
    if start_raw and not start_now:
        try:
            start_at = dt.datetime.fromisoformat(start_raw)
        except ValueError:
            return RedirectResponse("/jobs?error=date", status_code=303)
        start_at = local_to_utc(start_at)  # datetime-local = время оператора (МСК)
    end_raw = str(form.get("end_at", "")).strip()
    end_at = None
    if end_raw:
        try:
            end_at = dt.datetime.fromisoformat(end_raw)
        except ValueError:
            return RedirectResponse("/jobs?error=date", status_code=303)
        end_at = local_to_utc(end_at)
    if end_at is not None and start_at is not None and end_at <= start_at:
        return RedirectResponse("/jobs?error=end_before_start", status_code=303)
    try:
        # create_job — БД + APScheduler: вне event loop (см. web_preset_add)
        job = await run_in_threadpool(
            create_job, meeting_link=link, pwd=pwd, topic=topic,
            start_at=start_at, end_at=end_at,
            created_by=_actor_name(request))
    except ValueError:
        return RedirectResponse("/jobs?error=end_before_start", status_code=303)
    return RedirectResponse(f"/jobs/{job.id}", status_code=303)


@router.post("/jobs/{jid}/cancel")
def web_job_cancel(jid: int):
    try:
        job = cancel_job(jid)
    except (ValueError, TransitionRace) as e:
        # гонка со сменой статуса: недопустимый переход или статус менялся
        # всё время условного UPDATE — 409, а не 500
        raise HTTPException(409, str(e)) from e
    except KeyError:
        # встречу удалили между чтением статуса и transition
        raise HTTPException(404)
    if job is None:
        raise HTTPException(404)
    return HTMLResponse("ok")


@router.post("/jobs/{jid}/rename")
async def web_job_rename(jid: int, request: Request):
    form = await request.form()
    topic = str(form.get("topic", "")).strip()
    if not topic:
        raise HTTPException(422, "Название не может быть пустым")
    job = await run_in_threadpool(rename_job, jid, topic)
    if job is None:
        raise HTTPException(404)
    return JSONResponse({"ok": True, "topic": job.topic})


def _stored_start_utc(jid: int) -> dt.datetime | None:
    """Сохранённое начало встречи в UTC (БД отдаёт наивный UTC); None —
    встречи или начала нет. Синхронный SQLite — зовём через threadpool."""
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None or job.start_at is None:
            return None
        start = job.start_at
    return start if start.tzinfo else start.replace(tzinfo=dt.timezone.utc)


@router.post("/jobs/{jid}/update")
async def web_job_update(jid: int, request: Request):
    """Редактирование всех параметров ещё не начатой встречи."""
    form = await request.form()
    start_raw = str(form.get("start_at", "")).strip()
    end_raw = str(form.get("end_at", "")).strip()
    start_at = end_at = None
    try:
        if start_raw:
            start_at = local_to_utc(dt.datetime.fromisoformat(start_raw))
        if end_raw:
            end_at = local_to_utc(dt.datetime.fromisoformat(end_raw))
    except ValueError:
        raise HTTPException(422, "Некорректное время")
    link = str(form.get("meeting_link", "")).strip()
    if link and not link_valid(link):
        raise HTTPException(422, "Некорректная ссылка Zoom")
    if start_at is not None and start_at < dt.datetime.now(dt.timezone.utc):
        # Серверное зеркало клиентского правила страницы (validateJobEdit):
        # сохранение исходного (прошедшего) начала встречи разрешено — иначе
        # зависшая scheduled-встреча становится нередактируемой, — а перенос
        # на другое прошедшее время запрещён. Форму datetime-local не доверяем:
        # min/JS обходятся прямым POST. Сравнение с точностью до минуты —
        # форма шлёт минуты (step=60), клиент сверяет строки той же точности.
        cur_start = await run_in_threadpool(_stored_start_utc, jid)
        if cur_start is not None and (
                cur_start.replace(second=0, microsecond=0)
                != start_at.replace(second=0, microsecond=0)):
            raise HTTPException(422,
                                "Нельзя перенести встречу на прошедшее время")
        # встречи нет (или без start_at) — решение за update_job: 404/запись
    try:
        job = await run_in_threadpool(
            update_job, jid, meeting_link=link,
            pwd=str(form.get("pwd", "")).strip(),
            topic=str(form.get("topic", "")),
            start_at=start_at, end_at=end_at)
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return RedirectResponse(f"/jobs/{job.id}", status_code=303)


@router.post("/jobs/{jid}/delete")
def web_job_delete(jid: int):
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        if job.status in ("launching", "recording"):
            raise HTTPException(409, "Остановите встречу перед удалением")
    try:
        delete_job(jid)
    except JobBusy as e:
        # processing/uploading — гонка с воркером: удалять нельзя, только
        # отменять (P1-3)
        raise HTTPException(409, str(e))
    return RedirectResponse("/jobs", status_code=303)


@router.post("/jobs/{jid}/leave")
def web_job_leave(jid: int):
    r = api_job_leave(jid)
    return JSONResponse(r)


@router.post("/jobs/{jid}/vnc")
def web_job_vnc(jid: int, request: Request):
    return api_job_vnc(jid, request)


@router.post("/jobs/{jid}/rerun-llm")
def web_job_rerun_llm(jid: int):
    """Ручной перезапуск LLM-анализа после уточнения спикеров (кнопка в WEB)."""
    from ..core.pipeline import rerun_llm_analysis
    try:
        started = rerun_llm_analysis(jid)
    except KeyError:
        raise HTTPException(404)
    if not started:
        raise HTTPException(409, "перезапуск допустим только для done/awaiting_llm")
    return {"ok": True, "status": "processing"}


@router.post("/jobs/import-ics")
async def web_import_ics(file: UploadFile = File(...)):
    raw = await file.read(64 * 1024 * 1024 + 1)
    if len(raw) > 64 * 1024 * 1024:
        raise HTTPException(413, "Слишком большой .ics (макс. 64 МБ)")
    text = raw.decode("utf-8", errors="replace")
    # parse + N*(create_job+scheduler add) — тяжёлый синхронный код: внешний,
    # чтобы не блокировать event loop на все htmx-опросы
    from ..core.scheduler import import_ics, parse_ics
    try:
        # require_link=False: CANCEL со STATUS:CANCELLED обычно приходит без
        # Zoom-ссылки/DTSTART, но должен дойти до import_ics и отменить
        # ранее импортированную встречу (P2-9). События без ссылки/времени
        # import_ics отбрасывает сам — как раньше делал require_link=True.
        events = await run_in_threadpool(parse_ics, text, require_link=False)
    except Exception:  # noqa: BLE001 — битый календарь = 400, а не 500
        raise HTTPException(400, "Некорректный файл .ics") from None
    n = await run_in_threadpool(import_ics, text, events)
    return {"imported": n}


@router.get("/jobs/upload", response_class=HTMLResponse)
def web_upload_page(request: Request, job_id: int | None = None):
    return templates.TemplateResponse(request, "upload.html", {
        "request": request, "chunk_mb": uploads_svc.chunk_mb(),
        "upload_job_id": job_id})


def actual_recording_stats(job, audio) -> tuple[float | None, dt.datetime | None]:
    """Фактическая длительность записи (по аудиофайлу) и время её окончания.

    Длительность берётся из AudioFile.duration_s (wav приоритетнее mp3/webm),
    фактическое окончание = started_ts + длительность. Если данных ещё нет
    (например, запись не начата или аудио не загружено) — (None, None)."""
    priority = {"wav": 0, "mp3": 1, "webm": 2}
    candidates = [a for a in audio
                  if a.duration_s is not None and a.duration_s > 0]
    duration = None
    if candidates:
        best = min(candidates, key=lambda a: priority.get(a.kind, 3))
        duration = float(best.duration_s)
    started = job.started_ts
    end = None
    if duration is not None and started is not None:
        if started.tzinfo is None:
            started = started.replace(tzinfo=dt.timezone.utc)
        end = started + dt.timedelta(seconds=duration)
    return duration, end


@router.get("/jobs/{jid}", response_class=HTMLResponse)
def web_job_detail(request: Request, jid: int):
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        events = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid).order_by(SessionEvent.ts.desc()).limit(300)).all()
        audio = s.scalars(select(AudioFile).where(AudioFile.job_id == jid)).all()
        proto = s.scalars(select(Protocol).where(Protocol.job_id == jid)).first()
        reviews = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == jid,
            ReviewRequest.status == "pending")).all()
        up = s.scalars(select(Upload).where(
            Upload.job_id == jid).order_by(Upload.id.desc()).limit(1)).first()
    pwd_present = job.pwd_ref is not None
    with get_session() as s:
        parent = s.get(Job, job.parent_job_id) if job.parent_job_id else None
        children = s.scalars(select(Job).where(
            Job.parent_job_id == jid).order_by(Job.id)).all()
    sj = job.split_json or {}
    boundaries = sj.get("boundaries") or []
    vsess = vnc_svc.get_for_job(jid)
    if vsess:
        vsess["url"] = _vnc_payload(request, vsess)
    from ..core.stages import build_stages
    actual_duration, actual_end = actual_recording_stats(job, audio)
    return templates.TemplateResponse(request, "job_detail.html", {
        "request": request, "job": job, "events": events, "audio": audio,
        "protocol": proto, "reviews": reviews, "pwd_present": pwd_present,
        "upload": up, "stages": build_stages(jid), "vnc_session": vsess,
        "parent_job": parent, "child_jobs": children,
        "split_boundaries": boundaries,
        "split_boundary": sj.get("boundary_t"),
        "actual_duration": actual_duration, "actual_end": actual_end})


@router.get("/jobs/{jid}/log", response_class=HTMLResponse)
def web_job_log(request: Request, jid: int):
    from ..core.stages import build_stages
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
        events = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid).order_by(SessionEvent.ts.desc()).limit(300)).all()
    tpl = ("job_log.html" if request.headers.get("HX-Request") == "true"
           else "job_log_page.html")
    return templates.TemplateResponse(request, tpl, {
        "request": request, "job": job, "events": events,
        "stages": build_stages(jid)})


@router.get("/jobs/{jid}/stages", response_class=HTMLResponse)
def web_job_stages(request: Request, jid: int):
    from ..core.stages import build_stages
    with get_session() as s:
        job = s.get(Job, jid)
        if job is None:
            raise HTTPException(404)
    tpl = ("job_stages.html" if request.headers.get("HX-Request") == "true"
           else "job_stages_page.html")
    return templates.TemplateResponse(request, tpl, {
        "request": request, "job": job, "stages": build_stages(jid)})


@router.get("/protocols", response_class=HTMLResponse)
def web_protocols(request: Request):
    with get_session() as s:
        protos = s.scalars(select(Protocol).order_by(Protocol.created_ts.desc()).limit(200)).all()
        # только связанные встречи: `select(Job)` без фильтра грузил всю
        # таблицу каждый раз (сотни записей при выключенном retention)
        job_ids = {p.job_id for p in protos}
        jobs = ({j.id: j for j in s.scalars(select(Job).where(
            Job.id.in_(job_ids))).all()} if job_ids else {})
    return templates.TemplateResponse(request, "protocols.html", {
        "request": request, "protocols": protos, "jobs": jobs})


@router.get("/protocols/{pid}", response_class=HTMLResponse)
def web_protocol(request: Request, pid: int):
    with get_session() as s:
        p = s.get(Protocol, pid)
        if p is None:
            raise HTTPException(404)
        job = s.get(Job, p.job_id)
        segs = s.scalars(select(Segment).where(
            Segment.job_id == p.job_id, Segment.excluded.is_(False)
        ).order_by(Segment.t_start)).all()
        turns = job.diar_turns if job is not None else None
    from ..core.coalesce import coalesce_segments, expand_segments
    from ..core.protocol_md import safe_protocol_path
    segs = coalesce_segments(expand_segments(list(segs), turns))
    md = ""
    safe_md = safe_protocol_path(p.md_path)
    if safe_md is not None and safe_md.exists():
        md = safe_md.read_text(encoding="utf-8")
    return templates.TemplateResponse(request, "protocol_detail.html", {
        "request": request, "protocol": p, "job": job, "segments": segs, "md": md})


@router.get("/reviews", response_class=HTMLResponse)
def web_reviews(request: Request, job_id: int | None = None):
    with get_session() as s:
        crit = [ReviewRequest.status == "pending"]
        if job_id is not None:
            crit.append(ReviewRequest.job_id == job_id)
        pending = s.scalars(select(ReviewRequest).where(*crit)
                            .order_by(ReviewRequest.id.desc())).all()
        profiles = sorted(s.scalars(select(VoiceProfile)).all(),
                          key=lambda v: (v.employee_name or "").lower())
        # см. web_protocols: темы только для связанных встреч
        review_job_ids = {r.job_id for r in pending}
        jobs = ({j.id: j for j in s.scalars(select(Job).where(
            Job.id.in_(review_job_ids))).all()} if review_job_ids else {})
        # эталонные фрагменты: один запрос на все пары (job_id, cluster_label)
        pairs = {(r.job_id, r.cluster_label) for r in pending}
        grouped: dict[tuple[int, str], list[Segment]] = {p: [] for p in pairs}
        if pairs:
            conds = [and_(Segment.job_id == jid, Segment.speaker_id == label)
                     for jid, label in pairs]
            # voice_mix/voice_skip — не эталон этого голоса (два человека во
            # фрагменте / оператор отказался признавать голос): показывать их
            # в карточке кластера после пометки нельзя — оператор считает,
            # что кнопка не сработала
            for seg in s.scalars(select(Segment).where(
                    or_(*conds), Segment.excluded.is_(False),
                    Segment.speaker_source.notin_(("voice_mix", "voice_skip"))
                    ).order_by(Segment.t_start)).all():
                grouped[(seg.job_id, seg.speaker_id)].append(seg)
        refsegs = {r.id: grouped.get((r.job_id, r.cluster_label), [])
                   for r in pending}
        # кандидат voiceprint (r.candidate в шаблоне — не поле модели): без
        # этой карты страница показывала «голос не опознан» даже при hint.
        cand_ids = {r.candidate_profile_id for r in pending
                    if r.candidate_profile_id}
        cand_profiles = ({v.id: v for v in s.scalars(
            select(VoiceProfile).where(VoiceProfile.id.in_(cand_ids))).all()}
            if cand_ids else {})
        candidates = {r.id: cand_profiles.get(r.candidate_profile_id)
                      for r in pending}
    return templates.TemplateResponse(request, "reviews.html", {
        "request": request, "pending": pending, "profiles": profiles,
        "jobs": jobs, "refsegs": refsegs, "job_id": job_id,
        "candidates": candidates})


@router.get("/mail", response_class=HTMLResponse)
def web_mail(request: Request):
    """Почта: настройки только из .env, здесь — состояние и ручной опрос."""
    from ..core.mail_sync import recent_jobs, status as mail_status
    return templates.TemplateResponse(request, "mail.html", {
        "request": request, "mail": mail_status(), "jobs": recent_jobs()})


@router.get("/voices", response_class=HTMLResponse)
def web_voices(request: Request):
    with get_session() as s:
        profiles = list(s.scalars(select(VoiceProfile)).all())
    try:
        # профили уже загружены — collect_diagnostics не читает таблицу второй раз
        from ..core.voice_diagnostics import collect_diagnostics
        diagnostics = collect_diagnostics(profiles=profiles)
    except Exception as e:  # noqa: BLE001 — диагностика не должна ронять страницу
        diagnostics = {"error": str(e)}
    return templates.TemplateResponse(request, "voices.html", {
        "request": request, "profiles": profiles, "diag": diagnostics})
