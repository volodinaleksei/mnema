"""Единые пути рабочих данных (аудит 12.2026).

Раньше вычисление `DATA_DIR/jobs/<id>` (и производных каталогов) было
продублировано в восьми местах с разной нормализацией (`resolve()` только
в api). Здесь — один источник: `data_dir()` и его производные; api при
необходимости оборачивает в `.resolve()` сам.
"""
from __future__ import annotations

import os
from pathlib import Path


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "/data"))


def jobs_root() -> Path:
    return data_dir() / "jobs"


def job_dir(job_id: int | str) -> Path:
    return jobs_root() / str(job_id)


def job_paths(job_id: int, ensure: bool = True) -> dict[str, Path]:
    """Стандартные пути job: dir, raw.webm, meeting.wav/mp3, steno.md,
    полные копии. ensure=True — создать каталог (поведение бывшего
    worker.tasks._job_paths)."""
    d = job_dir(job_id)
    if ensure:
        d.mkdir(parents=True, exist_ok=True)
    return {"dir": d, "webm": d / "raw.webm", "wav": d / "meeting.wav",
            "mp3": d / "meeting.mp3", "steno": d / "steno.md",
            "full_wav": d / "meeting-full.wav",
            "full_mp3": d / "meeting-full.mp3"}


def uploads_dir() -> Path:
    return data_dir() / "uploads"


def archive_dir() -> Path:
    """Каталог архива протоколов (ARCHIVE_DIR, compose задаёт /data/archive)."""
    return Path(os.environ.get("ARCHIVE_DIR", "/data/archive"))


def screenshots_dir() -> Path:
    return data_dir() / "failure_screenshots"


def voice_samples_dir(vid: int | str) -> Path:
    return data_dir() / "voice_samples" / str(vid)


def mail_state_path() -> Path:
    return data_dir() / "mail_state.json"
