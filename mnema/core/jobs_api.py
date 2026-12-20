"""CRUD Job (бизнес-логика)."""
from __future__ import annotations

import datetime as dt
import re
import shutil
from pathlib import Path

from sqlalchemy import or_, select

from .db import get_session
from .models import Job, Notification, Protocol, ReviewRequest, SessionEvent
from .paths import job_dir, jobs_root
from .secrets_store import delete_pwd, store_pwd
from .validation import (ATTENDEE_EMAIL_MAX, ATTENDEE_MAX, ATTENDEE_NAME_MAX,
                         ATTENDEE_PARTSTAT_MAX, JOB_TOPIC_MAX, PWD_MAX,
                         clip_str)
from .zoom_link import extract_meeting_id, normalize_join_link


def _clean_attendees(attendees: list | None) -> list[dict] | None:
    """Санитизировать список участников перед записью в Job.attendees_json.

    None (источник без ATTENDEE) остаётся None; элементы без валидной почты
    отбрасываются, строки режутся до лимитов колонок (P2-1 симметрично
    topic/note), список режется до ATTENDEE_MAX. Идемпотентна: повторная
    очистка уже чищенного списка даёт тот же список (сравнение «изменились
    ли участники» обязано сравнивать одинаковые формы). partstat — статус
    ответа участника (PARTSTAT), при отсутствии NEEDS-ACTION (RFC 5545).
    """
    if attendees is None:
        return None
    out: list[dict] = []
    for item in attendees:
        if not isinstance(item, dict):
            continue
        email = clip_str((str(item.get("email") or "")).strip().lower(),
                         ATTENDEE_EMAIL_MAX, field="attendee.email")
        if not email or not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+", email):
            continue
        name = clip_str((str(item.get("name") or "")).strip(),
                        ATTENDEE_NAME_MAX, field="attendee.name")
        partstat = (clip_str((str(item.get("partstat") or "")).strip().upper(),
                             ATTENDEE_PARTSTAT_MAX,
                             field="attendee.partstat")
                    or "NEEDS-ACTION")
        out.append({"name": name, "email": email, "partstat": partstat})
        if len(out) >= ATTENDEE_MAX:
            break
    return out


def _stored_join_link(meeting_link: str | None) -> str | None:
    """join_link — только настоящий URL. Чистый номер встречи (9–11
    цифр) оставляем пустым: web-bot сам соберёт URL из RECORDER_URL_TEMPLATE.
    Иначе page.goto('123456789') падал (поддерживаемый ввод ломал запись)."""
    if not meeting_link:
        return None
    value = meeting_link.strip()
    if re.fullmatch(r"\d{9,11}", value):
        return None
    return normalize_join_link(value)


def create_job(*, meeting_link: str | None = None, meeting_id: str | None = None,
               pwd: str | None = None, topic: str = "",
               start_at: dt.datetime | None = None,
               end_at: dt.datetime | None = None,
               duration_max_min: int | None = None,
               created_by: str = "api",
               ics_uid: str | None = None,
               attendees: list | None = None) -> Job:
    src = meeting_link or (meeting_id or "")
    if not src:
        raise ValueError("Нужен meeting_link или meeting_id")
    mid, extracted_pwd = extract_meeting_id(src)
    if ics_uid:
        # P3-17: повторный import одного календаря (идущий от /import-ics,
        # перезапуск по расписанию) не должен штамповать дубли — UID события
        # уникален в пределах календаря.
        with get_session() as s:
            dup = s.scalars(select(Job).where(Job.ics_uid == ics_uid).limit(1)).first()
            if dup is not None:
                raise ValueError(f"встреча с UID {ics_uid} уже импортирована (job #{dup.id})")
    # аудит 12.2026: pwd уходит в секреты-файл (не в колонку) — без потолка
    # одно поле раздувало app_secrets.json на десятки мегабайт
    pwd = clip_str(pwd or extracted_pwd, PWD_MAX, field="meeting.pwd")
    join_link = _stored_join_link(meeting_link)
    if start_at is not None and start_at.tzinfo is None:
        from .tz import local_to_utc
        start_at = local_to_utc(start_at)  # наивный вход = локальное время оператора
    if end_at is not None and end_at.tzinfo is None:
        from .tz import local_to_utc
        end_at = local_to_utc(end_at)
    if end_at is not None and start_at is not None and end_at <= start_at:
        raise ValueError("Время окончания должно быть позже начала")
    # Postgres проверяет VARCHAR(512), SQLite — нет (P2-1): режем до записи,
    # чтобы длинное название из ICS/портала не давало 500.
    topic = clip_str(topic or "", JOB_TOPIC_MAX, field="job.topic") \
        or f"Meeting {mid}"
    immediate = start_at is None
    if immediate:
        start_at = dt.datetime.now(dt.timezone.utc)
    status = "scheduled"
    with get_session() as s:
        job = Job(zoom_meeting_id=mid, join_link=join_link,
                  pwd_ref=(store_pwd(mid, pwd) if pwd else None),
                  topic=topic, start_at=start_at,
                  end_at=end_at,
                  duration_max_min=duration_max_min, status=status,
                  created_by=created_by, ics_uid=ics_uid,
                  attendees_json=_clean_attendees(attendees))
        s.add(job)
        s.flush()
        s.add(SessionEvent(job_id=job.id, event="created",
                            detail=f"создал: {created_by} · запуск: "
                                   f"{'сразу' if immediate else 'по расписанию'}"))
        s.commit()
        s.refresh(job)
    from .scheduler import schedule_job_for
    schedule_job_for(job.id)
    return job


def _remove_launch_jobs(job_id: int) -> None:
    """Убрать отложенные push-и запуска: иначе отменённая встреча всё
    равно попадёт в очередь web-bot по date-job'у APScheduler."""
    try:
        from .scheduler import get_scheduler
        sch = get_scheduler()
        for jid in (f"launch:{job_id}", f"launch:{job_id}:retry"):
            try:
                sch.remove_job(jid)
            except Exception:  # noqa: BLE001 — задачи нет / scheduler не запущен
                pass
    except Exception:  # noqa: BLE001 — нет scheduler: отложенных задач нет
        pass


def cancel_job(job_id: int) -> Job | None:
    from .pipeline import transition
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return None
        cur = job.status
        if cur == "uploading":
            from .models import Upload
            for up in job.uploads:
                if up.status in ("pending", "uploading"):
                    up.status = "failed"
                    up.error = "отменено вместе со встречей"
                    Path(up.path).unlink(missing_ok=True)
            s.commit()
    if cur in ("recording", "launching"):
        from . import jobs_launch
        jobs_launch.request_stop(job_id)
    if cur in ("scheduled", "launching", "recording", "processing", "uploading"):
        job = transition(job_id, "cancelled", event="cancelled")
        _remove_launch_jobs(job_id)
        return job
    return job


def rename_job(job_id: int, topic: str) -> Job | None:
    """Меняем только название (topic); имя 'Встреча №' оставляем как есть.

    Пустая/отсутствующая topic -> 422 на уровне API, здесь возврат None
    если встречи нет.
    """
    topic = clip_str((topic or "").strip(), JOB_TOPIC_MAX, field="job.topic")
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return None
        old = job.topic
        job.topic = topic
        s.add(SessionEvent(job_id=job_id, event="renamed",
                           detail=f"'{old}' -> '{topic}'"))
        s.commit()
        s.refresh(job)
        return job


_KEEP = object()  # marker: поле не присылалось — не трогать (в отличие от None = очистить)


def update_job(job_id: int, *, meeting_link: str = "", pwd: str = "",
               topic: str = "", start_at: dt.datetime | None = None,
               end_at: dt.datetime | None | object = _KEEP,
               attendees: list | None = None) -> Job:
    """Параметры ЕЩЁ НЕ НАЧАТОЙ встречи (status scheduled).

    KeyError если встречи нет; ValueError при валидации или попытке
    редактировать запущенную встречу. Наивные start_at/end_at —
    локальное время оператора (как в create_job). Пустая pwd/ссылка —
    без изменения. После смены времени плановый запуск переназначается.
    attendees=None — список участников не трогаем; список (в т.ч. пустой) —
    перезаписываем сохранённый.
    """
    topic = clip_str((topic or "").strip(), JOB_TOPIC_MAX, field="job.topic")
    if not topic:
        raise ValueError("Название не может быть пустым")
    meeting_link = (meeting_link or "").strip()
    pwd = (pwd or "").strip()
    if start_at is not None and start_at.tzinfo is None:
        from .tz import local_to_utc
        start_at = local_to_utc(start_at)
    if end_at is not _KEEP and isinstance(end_at, dt.datetime) \
            and end_at.tzinfo is None:
        from .tz import local_to_utc
        end_at = local_to_utc(end_at)
    if isinstance(end_at, dt.datetime) and start_at is not None and end_at <= start_at:
        raise ValueError("Время окончания должно быть позже начала")
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            raise KeyError(job_id)
        if job.status != "scheduled":
            raise ValueError(
                "Менять параметры можно только до начала встречи")
        # если start_at не прислали, сравнивать с уже сохранённым началом
        # (БД отдаёт его наивным UTC): PATCH с одним end_at не должен
        # нейтрализовать проверку 'конец раньше начала'
        eff_start = start_at if isinstance(start_at, dt.datetime) else job.start_at
        if isinstance(end_at, dt.datetime) and isinstance(eff_start, dt.datetime):
            if eff_start.tzinfo is None:
                eff_start = eff_start.replace(tzinfo=dt.timezone.utc)
            if end_at <= eff_start:
                raise ValueError("Время окончания должно быть позже начала")
        job.topic = topic
        extracted_pwd = None
        if meeting_link:
            mid, extracted_pwd = extract_meeting_id(meeting_link)
            job.zoom_meeting_id = mid
            job.join_link = _stored_join_link(meeting_link)
        new_pwd = clip_str(pwd or extracted_pwd, PWD_MAX, field="meeting.pwd")
        if new_pwd:
            if job.pwd_ref:
                delete_pwd(job.pwd_ref)
            job.pwd_ref = store_pwd(job.zoom_meeting_id or str(job_id),
                                    new_pwd)
        if start_at is not None:
            job.start_at = start_at
        if end_at is not _KEEP:
            job.end_at = end_at  # None = очищено поле, _KEEP = не присылалось
        if attendees is not None:
            job.attendees_json = _clean_attendees(attendees)
        s.add(SessionEvent(job_id=job_id, event="updated",
                           detail="параметры встречи изменены"))
        s.commit()
        s.refresh(job)
    from .scheduler import schedule_job_for
    schedule_job_for(job.id)
    return job


class JobBusy(Exception):
    """Встречу нельзя удалить: воркер ещё пишет/обрабатывает её данные.

    Удаление во время processing/uploading — гонка с воркером: он продолжает
    писать в data/jobs/<id> после rmtree, а SQLite/Postgres могут отдать
    освободившийся id новой встрече (P1-3).
    """


DELETE_BUSY_STATUSES = ("processing", "uploading")


def delete_job(job_id: int) -> bool:
    """Полное удаление встречи: БД-записи + файлы на диске + secret.

    Возврат True ЕСЛИ встреча существовала и удалена, False если нет.
    Потомки разделения (parent_job_id) удаляются вместе с родителем,
    иначе FK-потомки осиротеют и дальнейшее удаление невозможно.

    Встречи в processing/uploading не удаляются (JobBusy): сначала их надо
    отменить, иначе воркер продолжит писать в уже удалённый каталог."""
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return False
        targets = [job_id]
        kids = s.scalars(select(Job.id).where(Job.parent_job_id == job_id)).all()
        targets = list(kids) + targets  # детей чистим раньше родителя (FK)
        statuses = dict(s.execute(
            select(Job.id, Job.status).where(Job.id.in_(targets))).all())
        busy = [tid for tid in targets
                if statuses.get(tid) in DELETE_BUSY_STATUSES]
    if busy:
        raise JobBusy(
            "Нельзя удалить встречу во время обработки — сначала отмените её")
    for tid in targets:
        _purge_job(tid)
        _remove_launch_jobs(tid)
        _remove_job_dir(tid)
    return True


def _remove_job_dir(job_id: int) -> None:
    """Удалить рабочий каталог data/jobs/<id> целиком (P1-3).

    _purge_job удаляет только пути, зарегистрированные в БД; meeting-full.wav/
    mp3, непринятые raw-чанки и прочие остатки оставались на диске. rmtree
    вызывается ПОСЛЕ unlink файлов из БД (порядок из _purge_job): протоколы и
    аудио могут лежать внутри этого же каталога.

    Удаляем только если путь — ровно jobs_root()/<целое id>: опечатка/id-строкой
    с «..» не должна снести соседний каталог или весь jobs_root.
    """
    if not isinstance(job_id, int) or job_id <= 0:
        return
    d = job_dir(job_id)
    if d.name != str(job_id) or d.parent != jobs_root():
        return
    shutil.rmtree(d, ignore_errors=True)


def _notification_job_condition(job_id: int):
    """SQL-условие для Notification, относящихся ровно к этому job (P3-11).

    У notifications нет колонки job_id: привязка живёт в dedup_key, который
    производители строят как job_failed:<id>:<reason>, confirm_end:<id>:<rid>,
    alert:<id>:<key>, awaiting_llm:<id>, protocol_ready:<id>,
    export_failed:<id>. Сравниваем id как целое поле через ':' (не подстрокой),
    поэтому job 7 не задевает job 17 и чужой confirm_end с request id = 7.
    data_json — запасной ключ для писем с нестандартным dedup_key (внешний
    /api/alert): там ищем точное JSON-поле "job_id" с границей запятой/скобкой.
    """
    exact = [f"{kind}:{job_id}" for kind in (
        "job_failed", "confirm_end", "alert",
        "awaiting_llm", "protocol_ready", "export_failed")]
    prefixed = [f"{kind}:{job_id}:" for kind in (
        "job_failed", "confirm_end", "alert")]
    payload = [f'%"job_id": {job_id},%', f'%"job_id": {job_id}}}%',
               f'%"job_id":{job_id},%', f'%"job_id":{job_id}}}%']
    return or_(
        Notification.dedup_key.in_(exact),
        *(Notification.dedup_key.startswith(p, autoescape=True)
          for p in prefixed),
        *(Notification.data_json.like(p) for p in payload),
    )


def _purge_job(job_id: int) -> None:
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return
        paths: list[str] = []
        for up in job.uploads:
            if up.path:
                paths.append(up.path)
        for a in job.audio_files:
            if a.path:
                paths.append(a.path)
        proto = s.scalars(select(Protocol).where(
            Protocol.job_id == job_id)).first()
        if proto:
            for p in (proto.md_path, proto.docx_path, proto.steno_md_path):
                if p:
                    paths.append(p)
        for e in job.events:
            s.delete(e)
        for a in job.audio_files:
            s.delete(a)
        for up in job.uploads:
            s.delete(up)
        for seg in job.segments:
            s.delete(seg)
        for rr in s.scalars(select(ReviewRequest).where(
                ReviewRequest.job_id == job_id)).all():
            s.delete(rr)
        from .models import ConfirmEndRequest, PendingCommand
        for cer in s.scalars(select(ConfirmEndRequest).where(
                ConfirmEndRequest.job_id == job_id)).all():
            if cer.screenshot_path:
                paths.append(cer.screenshot_path)
            s.delete(cer)
        for pc in s.scalars(select(PendingCommand).where(
                PendingCommand.job_id == job_id)).all():
            s.delete(pc)
        # P3-11: письма/уведомления привязаны к встрече только через
        # dedup_key/data_json (колонки job_id нет) — иначе строки оставались
        # до retention и журнал пух orphan'ами.
        for n in s.scalars(select(Notification).where(
                _notification_job_condition(job_id))).all():
            if n.screenshot_path:
                paths.append(n.screenshot_path)
            s.delete(n)
        # SessionHealth намеренно не трогаем: это общий журнал health-cron
        # без job_id, его строки относятся к сессии Zoom, а не к встрече;
        # возрастную чистку делает retention_purge.
        if proto:
            s.delete(proto)
        delete_pwd(job.pwd_ref)
        s.delete(job)
        s.commit()
    for p in paths:
        Path(p).unlink(missing_ok=True)
