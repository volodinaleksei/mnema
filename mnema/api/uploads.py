"""Загрузка архивных записей (/api/uploads*): чанки, finalize, source."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import select

from ..core.db import get_session
from ..core.models import Job, Upload
from ..core import uploads as uploads_svc
from .common import actor_name
from .media import ORIG_MIME, path_in_data_dir, serve_path as _serve_path

router = APIRouter()

class UploadInit(BaseModel):
    filename: str
    bytes_total: int | None = None
    job_id: int | None = None
    topic: str | None = None
    meeting_date: dt.datetime | None = None
    note: str | None = None


@router.post("/api/uploads")
def api_upload_init(body: UploadInit, request: Request):
    try:
        job, up = uploads_svc.create_upload(
            filename=body.filename, bytes_total=body.bytes_total,
            job_id=body.job_id, topic=body.topic or "",
            meeting_date=body.meeting_date, note=body.note,
            created_by=actor_name(request))
    except (OverflowError,) as e:
        raise HTTPException(413, str(e))
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"job_id": job.id, "upload_id": up.id,
            "offset": up.bytes_received, "chunk_mb": uploads_svc.chunk_mb()}


@router.get("/api/uploads/{uid}/offset")
def api_upload_offset(uid: int):
    try:
        off, status = uploads_svc.offset_of(uid)
    except KeyError:
        raise HTTPException(404)
    return {"offset": off, "status": status}


def _chunk_body_cap() -> int:
    # один POST чанка не должен быть больше штатного чанка с запасом.
    # Без потолка огромный POST = OOM API. (Суммарный размер файла проверяет
    # уже append_chunk по UPLOAD_MAX_GB — здесь именно ПОТОЛОК НА ЗАПРОС.)
    return (uploads_svc.chunk_mb() * 2 + 8) * 1024 * 1024


@router.post("/api/uploads/{uid}/chunk")
async def api_upload_chunk(uid: int, request: Request, offset: int | None = None):
    cap = _chunk_body_cap()
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > cap:
        raise HTTPException(413, f"Фрагмент больше {cap // 1024 // 1024} MB")
    # читаем с потолком, чтобы клиент с обманутым/неизвестным length не собрал
    # весь поток в RAM прежде чем мы его отвергнем. В append_chunk передаём
    # memoryview (аудит 12.2026): bytes(buf) раньше до 2x копировал чанк.
    buf = bytearray()
    async for piece in request.stream():
        buf += piece
        if len(buf) > cap:
            raise HTTPException(413, f"Фрагмент больше {cap // 1024 // 1024} MB")
    data = memoryview(buf)
    try:
        up = await run_in_threadpool(uploads_svc.append_chunk, uid, data, offset=offset)
    except (OverflowError,) as e:
        raise HTTPException(413, str(e))
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"offset": up.bytes_received, "status": up.status}


@router.post("/api/uploads/{uid}/finalize")
def api_upload_finalize(uid: int):
    try:
        job = uploads_svc.finalize(uid)
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "job_id": job.id, "status": job.status}


@router.post("/api/uploads/{uid}/cancel")
def api_upload_cancel(uid: int):
    try:
        job = uploads_svc.cancel_upload(uid)
    except KeyError:
        raise HTTPException(404)
    return {"ok": True, "job_id": job.id, "status": job.status if job else None}


@router.get("/api/jobs/{jid}/uploads/active")
def api_upload_active(jid: int):
    """Актуальная (недоконченная) загрузка встречи для возобновления."""
    with get_session() as s:
        if s.get(Job, jid) is None:
            raise HTTPException(404)
        up = s.scalars(select(Upload).where(
            Upload.job_id == jid,
            Upload.status.in_(("pending", "uploading")))
            .order_by(Upload.id.desc())).first()
    if up is None:
        return {"upload_id": None}
    real = Path(up.path).stat().st_size if Path(up.path).exists() else 0
    return {"upload_id": up.id, "filename": up.filename,
            "bytes_total": up.bytes_total,
            "offset": min(up.bytes_received, real), "status": up.status}


@router.get("/api/jobs/{jid}/source")
def api_job_source(request: Request, jid: int):
    """Раздача исходного архивного видео/audio (Range) для объектов source=upload."""
    with get_session() as s:
        if s.get(Job, jid) is None:
            raise HTTPException(404)
        up = s.scalars(select(Upload).where(
            Upload.job_id == jid, Upload.status == "complete")
            .order_by(Upload.id.desc())).first()
    if up is None or not Path(up.path).exists():
        raise HTTPException(404, "Исходный файл отсутствует")
    path = Path(up.path)
    if not path_in_data_dir(path):
        raise HTTPException(404, "Исходный файл отсутствует")
    mime = ORIG_MIME.get(path.suffix.lower(), "application/octet-stream")
    return _serve_path(path, mime, request)
