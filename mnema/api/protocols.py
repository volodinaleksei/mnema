"""Протоколы: выдача файлов, аудио с Range, правка имён сегментов."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..core.db import get_session
from ..core.models import Protocol, Segment
from ..core.protocol_md import safe_protocol_path
from ..core.validation import SPEAKER_NAME_MAX, clip_str
from .media import serve_audio as _serve_audio

router = APIRouter()

@router.get("/api/protocols/{pid}")
def api_protocol(pid: int, format: str = "md"):
    if format not in ("md", "docx", "json"):
        raise HTTPException(400, "format: md|docx|json")
    with get_session() as s:
        p = s.get(Protocol, pid)
        if p is None:
            raise HTTPException(404)
        if format == "json":
            return p.json_data or {}
        path = p.md_path if format == "md" else p.docx_path
        safe = safe_protocol_path(path)
        # запрещённый путь отвечаем как отсутствующий: не раскрываем факт запрета
        if safe is None or not safe.exists():
            raise HTTPException(404, "Файл протокола отсутствует")
        media = ("text/markdown" if format == "md" else
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        # no-store: протокол — персональные данные; на общем рабочем месте
        # браузер не должен оставлять его кеш после выхода оператора
        return FileResponse(safe, media_type=media, filename=safe.name,
                            headers={"Cache-Control": "no-store"})


@router.get("/api/protocols/{pid}/audio")
def api_protocol_audio(request: Request, pid: int, format: str = "mp3"):
    """FT-41: mp3|wav|webm с поддержкой Range."""
    with get_session() as s:
        p = s.get(Protocol, pid)
        if p is None:
            raise HTTPException(404)
        job_id = p.job_id
    return _serve_audio(job_id, format, request)


@router.get("/api/jobs/{jid}/audio")
def api_job_audio(request: Request, jid: int, format: str = "webm"):
    """Аудио для Job (mp3 доступен сразу после окончания записи — FT-41v)."""
    return _serve_audio(jid, format, request)

class SegmentPatch(BaseModel):
    # лимит числа правок в одном PATCH: без него телом до MAX_REQUEST_MB
    # можно гонять миллион DB-get'ов на запрос (аудит 12.2026)
    segments: list[dict] = Field(default_factory=list, max_length=2000)


@router.patch("/api/protocols/{pid}/segments")
def api_patch_segments(pid: int, body: SegmentPatch):
    """FT-32: исправление имён сегментов (и в опубликованном протоколе)."""
    with get_session() as s:
        p = s.get(Protocol, pid)
        if p is None:
            raise HTTPException(404)
        updated = 0
        for item in body.segments:
            sid = item.get("id")
            # bool — подкласс int: true без исключения читалось как id=1
            if isinstance(sid, bool) or not isinstance(sid, int):
                continue  # dict/list pk → ArgumentError → 500; просто пропускаем
            name = item.get("speaker_name")
            if not (isinstance(name, str) and name):
                continue  # dict/list/number имени → InterfaceError при bindinge
            # Postgres: VARCHAR(255) иначе DataError/500 на длинном имени (P2-1)
            name = clip_str(name.strip(), SPEAKER_NAME_MAX,
                            field="segment.speaker_name")
            if not name:
                continue
            seg = s.get(Segment, sid)
            if seg is None or seg.job_id != p.job_id:
                continue
            seg.speaker_name = name
            seg.speaker_source = "voiceprint"
            seg.needs_review = False
            updated += 1
        s.commit()
    if updated:
        from ..core.protocol_md import refresh_protocol
        refresh_protocol(pid)  # имена в выгрузках должны быть актуальными
    return {"updated": updated}
