"""Раздача файлов: Range (RFC 7233), MIME, защита путей внутри job.

Аудит 12.2026: раньше это жило в «божественном модуле» api/main.py вместе
со 82 маршрутами; вынесено, чтобы слой транспорта не смешивался с доменом.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from sqlalchemy import select

from ..core.db import get_session
from ..core.models import AudioFile
from .common import log

def data_root() -> Path:
    from ..core.paths import data_dir
    return data_dir().resolve()


def job_dir(job_id: int) -> Path:
    from ..core.paths import job_dir
    return job_dir(job_id).resolve()


def _path_injob_dir(path: str | Path, job_id: int) -> bool:
    """True если путь (после resolve) лежит внутри DATA_DIR/jobs/<id>."""
    try:
        return Path(path).resolve().is_relative_to(job_dir(job_id))
    except OSError:
        return False


def path_in_data_dir(path: str | Path) -> bool:
    """True если путь (после resolve) лежит внутри DATA_DIR."""
    try:
        return Path(path).resolve().is_relative_to(data_root())
    except OSError:
        return False


def safe_job_audio_path(value: str | None, job_id: int) -> str | None:
    """Принимаем только пути внутри каталога этого job (защита от чтения
    произвольных файлов через /finished -> /audio)."""
    if not value:
        return None
    if not _path_injob_dir(value, job_id):
        raise HTTPException(400, "audio path вне каталога job")
    return str(Path(value).resolve())


def parse_range(header: str, size: int):
    """RFC 7233 single-range -> (start, end) включительно, | 'unsatisfiable'
    (416) | 'invalid' (игнорируем, отдаём 200) | None (нет диапазона).

    Предупреждение: `bytes=-500` — ЭТО ПОСЛЕДНИЕ 500 байтов, а не 0..500;
    нечёткий header не должен давать 500; start>=size -> 416."""
    if not header.startswith("bytes="):
        return None
    spec = header[6:]
    if "," in spec:  # многодиапазонный запрос — просто отдаём file целиком
        return None
    start_s, _, end_s = spec.partition("-")
    try:
        if start_s == "" and end_s == "":
            return "invalid"
        if start_s == "":  # suffix: последние N байтов
            suffix = int(end_s)
            if suffix <= 0 or size == 0:
                return "unsatisfiable"
            return max(0, size - suffix), size - 1
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    except ValueError:
        return "invalid"
    if size == 0 or start >= size:
        return "unsatisfiable"
    if start > end:
        return "invalid"
    return start, min(end, size - 1)


def serve_path(path: Path, mime: str, request: Request | None):
    """Аудит 12.2026: файл мог исчезнуть (retention/delete_job) между
    проверкой is_file() у вызывающей стороны и stat/open здесь — гонка
    давала необработанный OSError (500). stat выполняем здесь и любой
    OSError до начала ответа конвертируем в 404.

    Cache-Control: no-store — аудио/скриншоты содержат персональные данные;
    на общем рабочем месте браузер не должен оставлять их кеш."""
    try:
        size = path.stat().st_size
    except OSError as e:
        raise HTTPException(404, "Файл недоступен") from e
    range_header = request.headers.get("range") if request else None
    parsed = parse_range(range_header, size) if range_header else None
    if parsed == "unsatisfiable":
        return Response(status_code=416, headers={
            "Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes",
            "Cache-Control": "no-store"})
    if isinstance(parsed, tuple):
        start, end = parsed
        length = end - start + 1

        def chunks():
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    data = f.read(min(64 * 1024, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data
        return StreamingResponse(chunks(), status_code=206, media_type=mime, headers={
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
            "Cache-Control": "no-store",
        })
    return FileResponse(path, media_type=mime,
                        headers={"Accept-Ranges": "bytes",
                                 "Cache-Control": "no-store"})


ORIG_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
    ".mov": "video/quicktime", ".avi": "video/x-msvideo", ".wmv": "video/x-ms-wmv",
    ".webm": "video/webm", ".flv": "video/x-flv", ".ts": "video/mp2t",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".3gp": "video/3gpp",
    ".m4a": "audio/mp4", ".aac": "audio/aac", ".opus": "audio/opus",
    ".ogg": "audio/ogg", ".oga": "audio/ogg", ".flac": "audio/flac",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".amr": "audio/amr",
}


def serve_audio(job_id: int, fmt: str, request: Request | None):
    if fmt not in ("mp3", "wav", "webm"):
        raise HTTPException(400, "format: mp3|wav|webm")
    with get_session() as s:
        a = s.scalars(select(AudioFile).where(
            AudioFile.job_id == job_id, AudioFile.kind == fmt)).first()
    if a is None or not _path_injob_dir(a.path, job_id):
        raise HTTPException(404, f"аудио {fmt} отсутствует")
    path = Path(a.path).resolve()
    if not path.exists():
        raise HTTPException(404, f"аудио {fmt} отсутствует")
    mime = {"mp3": "audio/mpeg", "wav": "audio/wav", "webm": "audio/webm"}[fmt]
    return serve_path(path, mime, request)


SAMPLE_MIME = {".webm": "audio/webm", ".wav": "audio/wav", ".mp3": "audio/mpeg",
               ".ogg": "audio/ogg", ".m4a": "audio/mp4"}

