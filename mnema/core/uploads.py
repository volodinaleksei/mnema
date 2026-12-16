"""Загрузки архивных записей совещаний (video/audio) на встрече source=upload.

Возобновляемая загрузка (resumable): создаётся Job+Upload, затем чанки
доклеиваются во временный файл; finalize проверяет аудиодорожку и
запускает штатный конвейер (run_asr_pipeline).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import os
import shutil
import uuid
from pathlib import Path

from sqlalchemy import select

from . import settings
from .audio import MEDIA_EXTENSIONS, probe_media
from .db import get_session
from .models import Job, SessionEvent, Upload
from .validation import JOB_NOTE_MAX, JOB_TOPIC_MAX, clip_str


def _upload_lock_path(upload_id: int) -> Path:
    return _uploads_dir() / f".up{upload_id}.lock"


def _drop_upload_lock(upload_id: int) -> None:
    """Убрать lock-файл по терминальному статусу upload'а. Независимый unlink
    безопасен: держатель старых flock'ов досыпает на своём inode, а любой
    новый append_chunk после коммита видит терминальный статус и отвергается
    до обращения к локу."""
    try:
        _upload_lock_path(upload_id).unlink(missing_ok=True)
    except OSError:
        pass


@contextlib.contextmanager
def _upload_lock(upload_id: int):
    """Кросс-процессная/интерпоточная сериализация дописывания одного
    upload'а: два параллельных POST с одним offset'ом раньше проходили проверку
    `eff != cur` оба и портили файл интерливанными байтами. Держим LOCK_EX
    на соседнем lock-файле от чтения bytes_received до коммита."""
    lock_path = _upload_lock_path(upload_id)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def max_upload_bytes() -> int:
    return int(float(settings.get("UPLOAD_MAX_GB", "8") or 8) * 1024 ** 3)


def chunk_mb() -> int:
    return int(settings.get("UPLOAD_CHUNK_MB", "16") or 16)


def keep_source() -> bool:
    return settings.get_bool("KEEP_UPLOADED_SOURCE", True)


def _uploads_dir() -> Path:
    from .paths import uploads_dir
    d = uploads_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _free_bytes(path: Path) -> int | None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(str(path)).free
    except OSError:
        return None


def _check_free_space(need: int | None) -> None:
    """При известном размере — требовать free >= need * UPLOAD_CONCURRENT_RESERVE.

    P2-11: раньше запас считался под ОДНУ загрузку; два параллельных
    архива по 8 GB проходили проверку оба и добивали диск до нуля.
    Без размера — только что диск очищен (не блокируем создание
    временного файла загрузки)."""
    if need is None:
        return
    reserve = max(1, int(settings.get("UPLOAD_CONCURRENT_RESERVE", "2") or 2))
    from .paths import data_dir
    free = _free_bytes(data_dir())
    if free is not None and free < need * reserve:
        raise ValueError("На диске мало свободного места для загрузки "
                         "(с запасом на параллельные загрузки)")


def sanitize_filename(filename: str | None) -> str:
    name = Path(filename or "upload.bin").name.strip()
    name = name.replace("/", "_").replace("\\", "_")
    if not name or name in (".", ".."):
        return "upload.bin"
    return name[:200]


def _media_ext(filename: str) -> str | None:
    ext = Path(filename).suffix.lower()
    return ext if ext in MEDIA_EXTENSIONS else None


def max_concurrent_uploads() -> int:
    try:
        return max(1, int(settings.get("UPLOAD_MAX_CONCURRENT", "4") or 4))
    except ValueError:
        return 4


def _active_uploads_count(s) -> int:
    return len(s.scalars(select(Upload).where(
        Upload.status.in_(("pending", "uploading")))).all())


def create_upload(*, filename: str, bytes_total: int | None = None,
                  job_id: int | None = None, topic: str = "",
                  meeting_date: dt.datetime | None = None,
                  note: str | None = None, created_by: str = "web") -> tuple[Job, Upload]:
    """Создать встречу-архив (или дошить загрузку к существующей).

    Возвращает (job, upload). Ошибки — ValueError (400) / OverflowError (413)."""
    # Postgres проверяет VARCHAR(512/255), SQLite — нет (P2-1): длинная тема
    # или заметка из формы/API не должна давать DataError/500.
    topic = clip_str((topic or "").strip(), JOB_TOPIC_MAX, field="job.topic")
    note = clip_str(note.strip() if note else None, JOB_NOTE_MAX,
                    field="job.note")
    if job_id is None and not topic:
        raise ValueError("Укажите тему встречи")
    ext = _media_ext(filename)
    if ext is None:
        raise ValueError("Файл не поддерживается; ожидается аудио/видео: "
                         + " ".join(sorted(MEDIA_EXTENSIONS)))
    if bytes_total is not None and bytes_total <= 0:
        raise ValueError("Пустой файл")
    cap = max_upload_bytes()
    if bytes_total is not None and bytes_total > cap:
        raise OverflowError(f"Файл больше лимита {cap // 1024 ** 3} ГБ (UPLOAD_MAX_GB)")
    fname = sanitize_filename(filename)
    with get_session() as s:
        if job_id is not None:
            job = s.get(Job, job_id)
            if job is None:
                raise KeyError(job_id)
            if job.source != "upload":
                raise ValueError("Загрузка допустима только для встреч типа архив")
            if job.status not in ("uploading", "failed"):
                raise ValueError(f"Загрузка недоступна при статусе {job.status}")
            active = s.scalars(select(Upload).where(
                Upload.job_id == job.id,
                Upload.status.in_(("pending", "uploading")))).first()
            if active is not None:
                raise ValueError("Для этой встречи уже идёт загрузка")
        else:
            if _active_uploads_count(s) >= max_concurrent_uploads():
                raise ValueError(
                    "Слишком много одновременных загрузок; "
                    "дождитесь завершения текущих")
            if meeting_date is not None and meeting_date.tzinfo is None:
                from .tz import local_to_utc
                meeting_date = local_to_utc(meeting_date)
            _check_free_space(bytes_total)
            job = Job(zoom_meeting_id=None, source="upload", topic=topic,
                      start_at=(meeting_date
                                or dt.datetime.now(dt.timezone.utc)),
                      status="uploading", note=note,
                      created_by=f"{created_by}:upload")
            s.add(job)
            s.flush()
            s.add(SessionEvent(job_id=job.id, event="created",
                               detail=f"архив-загрузка · файл: {fname}"))
        uid = uuid.uuid4().hex
        tmp_path = _uploads_dir() / f"{uid}{ext}"
        tmp_path.touch()
        up = Upload(job_id=job.id, filename=fname, path=str(tmp_path),
                    bytes_total=bytes_total, status="pending")
        s.add(up)
        s.commit()
        s.refresh(job)
        s.refresh(up)
        return job, up


def append_chunk(upload_id: int, data: bytes, offset: int | None = None) -> Upload:
    """Дописать chunk в позиции offset (по умолчанию — текущий bytes_received).

    При обрыве client всегда сашивает /offset, поэтому offset всегда должен
    совпадать с полученным; любое расхождение = ошибка, чтобы не испортить
    файл пропуском или дублированием байтов."""
    if len(data) == 0:  # не bool(data): принимаем и memoryview (аудит 12.2026)
        raise ValueError("Пустые данные фрагмента")
    with _upload_lock(upload_id), get_session() as s:
        up = s.get(Upload, upload_id)
        if up is None:
            raise KeyError(upload_id)
        if up.status not in ("pending", "uploading"):
            raise ValueError(f"Загрузка в статусе {up.status} недопустима")
        cur = up.bytes_received
        eff = cur if offset is None else offset
        if eff != cur:
            raise ValueError(f"Несовпадение offset: запрошен {eff}, получено {cur}")
        cap = max_upload_bytes()
        new_size = cur + len(data)
        if new_size > cap:
            raise OverflowError(f"Превышен лимит {cap // 1024 ** 3} ГБ (UPLOAD_MAX_GB)")
        if up.bytes_total is not None and new_size > up.bytes_total:
            raise ValueError("Данных больше, чем размер файла")
        path = Path(up.path)
        with open(path, "r+b" if path.exists() else "wb") as f:
            f.seek(cur)
            f.write(data)
        up.bytes_received = new_size
        up.status = "uploading"
        s.commit()
        s.refresh(up)
        return up


def offset_of(upload_id: int) -> tuple[int, str]:
    with get_session() as s:
        up = s.get(Upload, upload_id)
        if up is None:
            raise KeyError(upload_id)
        # fault-tolerant: фактический размер файла на диске
        real = Path(up.path).stat().st_size if Path(up.path).exists() else 0
        return min(up.bytes_received, real), up.status


def finalize(upload_id: int) -> Job:
    """Проверка аудиодорожки -> перенос в jobs/<id>/raw<ext> -> processing + ASR.

    Длительный ffprobe выполняется ВНЕ сессии БД, чтобы не блокировать
    SQLite (сериализует писателей) на время валидации файла в несколько GB."""
    from .pipeline import transition
    with get_session() as s:
        up = s.get(Upload, upload_id)
        if up is None:
            raise KeyError(upload_id)
        job_id = up.job_id
        state = up.status
        path = Path(up.path)
        expected = up.bytes_total
    if state not in ("pending", "uploading"):
        raise ValueError(f"Загрузка в статусе {state} уже завершена")
    if not path.exists() or path.stat().st_size == 0:
        with get_session() as s:
            up = s.get(Upload, upload_id)
            up.status = "failed"
            up.error = "файл загрузки отсутствует"
            s.commit()
        _drop_upload_lock(upload_id)
        raise ValueError("Файл загрузки отсутствует")
    if expected is not None and path.stat().st_size < expected:
        raise ValueError("Файл загружен не полностью")
    probe = probe_media(path)  # долго; без сессии БД
    with get_session() as s:
        up = s.get(Upload, upload_id)
        # повторная проверка: параллельная отмена/финализация могла изменить состояние
        if up.status not in ("pending", "uploading"):
            raise ValueError(f"Загрузка в статусе {up.status} уже завершена")
        if not probe["ok"]:
            up.status = "failed"
            up.error = probe["error"]
            s.commit()
            _drop_upload_lock(upload_id)
            raise ValueError(probe["error"] or "не удалось провести валидацию")
        duration = probe["duration_s"] or 0.0
        ext = path.suffix.lower()
        # перенос в канонический каталог job'а
        from .paths import job_dir
        dest_dir = job_dir(job_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"raw{ext}"
        if ext == ".webm":
            dest = dest_dir / "raw.webm"
        if dest.exists():
            dest.unlink()
        shutil.move(str(path), str(dest))
        up.path = str(dest)
        up.status = "complete"
        up.duration_s = duration
        up.bytes_received = dest.stat().st_size
        up.bytes_total = up.bytes_total or dest.stat().st_size
        from .models import AudioFile
        exists = s.scalars(select(AudioFile).where(
            AudioFile.job_id == job_id,
            AudioFile.kind == ext.lstrip("."))).first()
        if exists is None:
            s.add(AudioFile(job_id=job_id, kind=ext.lstrip("."), path=str(dest),
                            bytes=dest.stat().st_size, duration_s=duration))
        s.add(SessionEvent(job_id=job_id, event="upload_complete",
                           detail=f"файл: {dest.name} · {dest.stat().st_size} Б · "
                                  f"{duration:.1f} с"))
        s.commit()
    transition(job_id, "processing", event="upload_finished")
    from .queue import enqueue_job
    enqueue_job("prep", "mnema.worker.tasks.run_orchestrate", job_id)
    _drop_upload_lock(upload_id)
    with get_session() as s:
        return s.get(Job, job_id)


def cancel_upload(upload_id: int) -> Job:
    """Отмена активной загрузки: удаляет временный файл, шаг transition->cancelled."""
    with get_session() as s:
        up = s.get(Upload, upload_id)
        if up is None:
            raise KeyError(upload_id)
        job_id = up.job_id
        if up.status in ("pending", "uploading"):
            up.status = "failed"
            up.error = "отменено оператором"
            Path(up.path).unlink(missing_ok=True)
            s.commit()
            _drop_upload_lock(upload_id)
    from .pipeline import transition
    with get_session() as s:
        job = s.get(Job, job_id)
        cur = job.status if job else None
    if cur in ("uploading",):
        return transition(job_id, "cancelled", event="upload_cancelled")
    return job


def gc_stale_uploads(max_age_hours: int = 24) -> int:
    """Удаление осиротевших частичных загрузок старше N часов (maintenance).

    P2-11: раньше обрабатывался только pending/uploading — осиротевшие
    tmp-файлы failed-upload'ов (напр. probe не прошёл, клиент бросил после
    отказа) лежали на диске до 8 GB каждый. failed-записи: fail-пути в
    finalize/cancel уже удаляют файл, но если процесс умер между
    пометкой и unlink — GC подберёт. complete (данные в jobs/<id>) не трогает."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=max_age_hours)
    removed = 0
    stale_job_ids: set[int] = set()
    with get_session() as s:
        rows = s.scalars(select(Upload).where(
            Upload.status.in_(("pending", "uploading", "failed")))).all()
        for up in rows:
            ts = up.updated_ts or up.created_ts
            if ts is None:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.timezone.utc)
            if ts >= cutoff:
                continue
            removed_bytes = 0
            try:
                p = Path(up.path)
                if p.exists():
                    removed_bytes = p.stat().st_size
                p.unlink(missing_ok=True)
            except OSError:
                pass
            stale_job_ids.add(up.job_id)
            if up.status == "failed":
                # fail-пути могут не дойти до unlink — добираем файл, без
                # повторной пометки статуса и без дублей в журнале
                if removed_bytes:
                    s.add(SessionEvent(job_id=up.job_id, event="upload_gc",
                                       detail=f"failed tmp: {up.filename} "
                                              f"({removed_bytes} Б)"))
                    removed += 1
                continue
            up.status = "failed"
            up.error = "очищено по тайм-ауту загрузки"
            s.add(SessionEvent(job_id=up.job_id, event="upload_gc",
                               detail=str(up.filename)))
            _drop_upload_lock(up.id)
            removed += 1
        s.commit()
    # Осиротевшая загрузка оставляла Job в uploading навсегда: deploy-guard
    # считает uploading активным и блокирует выстраивание стека. Закрываем
    # только те job'ы, которые действительно ещё в uploading (другой upload
    # мог успеть перевести job в processing).
    for jid in stale_job_ids:
        with get_session() as s:
            job = s.get(Job, jid)
            st = job.status if job else None
        if st == "uploading":
            try:
                from .pipeline import transition
                transition(jid, "cancelled", event="upload_gc_cancelled")
            except Exception:  # noqa: BLE001 — статус уже сменился
                pass
    return removed
