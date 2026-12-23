"""Реестр голосов (/api/voice-profiles*): CRUD, эталоны, кластеры."""
from __future__ import annotations

import datetime as dt
import os
import secrets
import threading
import time
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import select

from ..core import settings
from ..core.db import get_session
from ..core.models import AudioFile, Job, Protocol, ReviewRequest, Segment, VoiceProfile
from ..core.validation import (EMPLOYEE_ID_MAX, EMPLOYEE_NAME_MAX,
                               POSITION_MAX, clip_str, normalize_name)
from .common import log
from .media import SAMPLE_MIME, path_in_data_dir, serve_path as _serve_path

router = APIRouter()

@router.get("/api/voice-profiles")
def api_profiles():
    from ..core.voice_diagnostics import profile_summary
    with get_session() as s:
        rows = s.scalars(select(VoiceProfile)).all()
        out = []
        for v in rows:
            item = {"id": v.id, "employee_name": v.employee_name,
                    "employee_id": v.employee_id, "position": v.position,
                    "samples": len(v.sample_paths or []),
                    "consent": v.consent_ts is not None,
                    "match_stats": v.match_stats}
            ps = profile_summary(s, v)
            item.update({"embedding_model": ps["embedding_model"],
                         "dims": ps["dims"],
                         "compatible_vectors": ps["compatible_vectors"],
                         "needs_reembed": ps["needs_reembed"],
                         "repair_sources": ps["repair_sources"]})
            out.append(item)
        return out


_VOICE_CALIB_MIN_INTERVAL_S = 15.0
_voice_calib_lock = threading.Lock()
_voice_calib_last_ts = [0.0]


@router.get("/api/voice-diagnostics")
def api_voice_diagnostics(calibration: bool = False):
    """Сводка распознавания голосов: профили, сегменты, уточнения,
    диаризация. Калибровка порогов (тяжёлый попарный расчёт) — только с
    ?calibration=1; между расчётами пауза _VOICE_CALIB_MIN_INTERVAL_S (как у
    /api/capabilities?force=1), частые вызовы получают skipped вместо нового
    расчёта."""
    from ..core.voice_diagnostics import collect_diagnostics
    throttled = False
    if calibration:
        with _voice_calib_lock:
            now = time.monotonic()
            if now - _voice_calib_last_ts[0] < _VOICE_CALIB_MIN_INTERVAL_S:
                throttled = True  # вместо пересчёта — skipped-ответ
            else:
                _voice_calib_last_ts[0] = now
    out = collect_diagnostics(include_calibration=calibration and not throttled)
    if throttled:
        out["calibration"] = {"skipped":
                              "частые запросы калибровки: повторите через 15 с"}
    return out


def _queue_task(func_name: str) -> dict:
    from ..core.queue import enqueue_job
    try:
        rq = enqueue_job("speaker", func_name, dedupe=True, dedupe_started=True)
    except Exception as e:  # noqa: BLE001 — redis недоступен: честный queued=false
        log.warning("enqueue %s failed: %s", func_name, e)
        rq = None
    return {"ok": True, "queued": rq is not None}


@router.post("/api/voice-profiles/repair")
def api_repair_profiles():
    """Пересобрать эталоны несовместимых/пустых профилей (worker)."""
    return _queue_task("mnema.worker.tasks.run_repair_profiles")


@router.post("/api/voice-profiles/rematch-pending")
def api_rematch_pending():
    """Пере-матчить встречи с pending-уточнениями по текущим эталонам."""
    return _queue_task("mnema.worker.tasks.run_rematch_pending")


class ProfileIn(BaseModel):
    employee_name: str
    employee_id: str | None = None
    position: str | None = None
    consent: bool = False


@router.post("/api/voice-profiles")
def api_create_profile(body: ProfileIn):
    """Регистрация голоса (embedding досылается через samples)."""
    if not body.consent:
        raise HTTPException(400, "GT-31: без согласия профиль не создаётся")
    # employee_name — обязательное поле: пустое после trim отклоняем (как в
    # PATCH), длинное режем до VARCHAR(255) (P2-1, Postgres иначе даёт 500).
    try:
        name = normalize_name(body.employee_name, EMPLOYEE_NAME_MAX,
                              field="voice_profile.employee_name")
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    with get_session() as s:
        v = VoiceProfile(employee_name=name,
                         employee_id=clip_str(body.employee_id, EMPLOYEE_ID_MAX,
                                              field="voice_profile.employee_id"),
                         position=clip_str((body.position or "").strip() or None,
                                           POSITION_MAX,
                                           field="voice_profile.position"),
                         consent_ts=dt.datetime.now(dt.timezone.utc))
        s.add(v)
        s.commit()
        s.refresh(v)
        return {"id": v.id}


@router.delete("/api/voice-profiles/{vid}")
def api_delete_profile(vid: int):
    """Удаление профиля + эталонов и embedding."""
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        if v is None:
            raise HTTPException(404)
        for p in (v.sample_paths or []):
            try:
                Path(p).unlink(missing_ok=True)
            except OSError:
                pass
        # ReviewRequest.candidate_profile_id — FK без ON DELETE: на Postgres
        # удаление профиля с историей сравнений упало бы. Историю оставляем,
        # ссылку на удалённый профиль — обнуляем.
        for r in s.scalars(select(ReviewRequest).where(
                ReviewRequest.candidate_profile_id == vid)).all():
            r.candidate_profile_id = None
        s.delete(v)
        s.commit()
    return {"ok": True}


def _stream_upload_to(file: UploadFile, dest: Path, max_bytes: int) -> int:
    """Переписывает upload чанками с потолком: `write_bytes(await file.read())`
    держал весь file в RAM (10 GB POST = 10 GB RSS) и пускал quality_gate
    лишь после полной записи."""
    written = 0
    with open(dest, "wb") as out:
        while True:
            chunk = file.file.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                out.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(413, f"Файл больше {max_bytes // 1024 // 1024} MB")
            out.write(chunk)
    return written


def sample_max_bytes() -> int:
    return int(settings.get_float("SAMPLE_MAX_MB", 64) * 1024 * 1024)


def _sample_stamp() -> str:
    """База имени эталона: время UTC с точностью до секунды (как раньше)."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")


def _unique_sample_path(dest_dir: Path) -> Path:
    """P3-10: уникальный путь эталона, даже если записи идут в одну секунду.

    Старый формат `sample_<секунда>.webm` давал двум upload'ам один и тот же
    файл: второй затирал первый, а профиль дважды ссылался на одну запись.
    База имени сохранена (старые файлы читаются через sample_paths как прежде,
    без разбора имени), уникальность даёт случайный суффикс. Файл резервируется
    атомарно через O_EXCL: при коллизии имя перегенерируется, а не перезаписывает
    чужой эталон.
    """
    stamp = _sample_stamp()
    for _ in range(100):
        cand = dest_dir / f"sample_{stamp}_{secrets.token_hex(4)}.webm"
        try:
            fd = os.open(cand, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        os.close(fd)
        return cand
    raise HTTPException(500, "не удалось выделить имя файла эталона")


@router.post("/api/voice-profiles/{vid}/sample")
async def api_upload_sample(vid: int, file: UploadFile = File(...)):
    """Запись с микрофона (MediaRecorder webm). Embedding считает
    WORKER (там pyannote + GPU): в api-без-ASR раньше записывался 32-D
    hash-заглушка, который безвозвратно портил профиль (cosine к 512-D
    эталонам ~0). Если API собран с ASR — считаем inline, иначе в очередь.

    Удалённый режим кэширует: качество проверяется здесь (ffmpeg есть
    в обоих образах), embedding — в worker. Тяжёлые шаги (ffprobe в
    quality_gate, инференс pyannote) уходят в threadpool, чтобы не вешать
    event loop (htmx-опросы, статусы от web-bot) на десятки секунд."""
    with get_session() as s:
        if s.get(VoiceProfile, vid) is None:
            raise HTTPException(404)
    from ..core.paths import voice_samples_dir
    dest_dir = voice_samples_dir(vid)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = _unique_sample_path(dest_dir)
    try:
        await run_in_threadpool(_stream_upload_to, file, dest, sample_max_bytes())
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    from ..core.speaker import _embedding_backend, compute_embedding_for_file, quality_gate
    ok, reason = await run_in_threadpool(quality_gate, dest)
    if not ok:
        dest.unlink(missing_ok=True)
        return {"ok": False, "reason": reason}
    if _embedding_backend() == "pyannote":
        emb = await run_in_threadpool(compute_embedding_for_file, dest)
        if not emb:
            dest.unlink(missing_ok=True)
            return {"ok": False,
                    "reason": "не удалось построить embedding (сработало?)"}
        with get_session() as s:
            v = s.get(VoiceProfile, vid)
            if v is None:
                raise HTTPException(404)
            v.sample_paths = list(v.sample_paths or []) + [str(dest)]
            _append_sample_ref(s, v, emb)
            s.commit()
        return {"ok": True}
    # api без pyannote: эталон добавляется (DATA_DIR — общий volume с worker),
    # embedding поставит worker
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        if v is None:
            raise HTTPException(404)
        v.sample_paths = list(v.sample_paths or []) + [str(dest)]
        s.commit()
    from ..core.queue import enqueue_job
    enqueued = enqueue_job("speaker", "mnema.worker.tasks.run_profile_sample_enroll",
                           vid, str(dest)) is not None
    return {"ok": True, "pending_embedding": True, "worker_queued": enqueued}


def _append_sample_ref(s, v: VoiceProfile, emb: list[float]) -> None:
    """Добавить эталон записи в сеть ref_embeddings (идемпотентность по пути)."""
    from ..core.speaker_backfill import append_ref
    append_ref(v, emb, f"path:{v.sample_paths[-1] if v.sample_paths else 'ref'}")


def _profile_or_404(vid: int):
    with get_session() as s:
        return s.get(VoiceProfile, vid)


def _profile_sample_paths(vid: int) -> list[str]:
    v = _profile_or_404(vid)
    if v is None:
        raise HTTPException(404)
    return list(v.sample_paths or [])


@router.get("/api/voice-profiles/{vid}/samples")
def api_profile_samples(vid: int):
    """Список эталонов профиля: каждый доступен для прослушивания по url."""
    out = []
    for i, p in enumerate(_profile_sample_paths(vid)):
        path = Path(p)
        out.append({"index": i, "name": path.name, "exists": path.is_file(),
                    "size": path.stat().st_size if path.is_file() else None,
                    "url": f"/api/voice-profiles/{vid}/samples/{i}"})
    return out


@router.get("/api/voice-profiles/{vid}/samples/{idx}")
def api_profile_sample_file(request: Request, vid: int, idx: int):
    """Прослушивать / скачивать один эталон (Range поддерживается)."""
    paths = _profile_sample_paths(vid)
    if idx < 0 or idx >= len(paths) or not Path(paths[idx]).is_file():
        raise HTTPException(404, "Эталон отсутствует")
    path = Path(paths[idx])
    if not path_in_data_dir(path):
        raise HTTPException(404, "Эталон отсутствует")
    return _serve_path(path, SAMPLE_MIME.get(path.suffix.lower(),
                                             "application/octet-stream"), request)


@router.delete("/api/voice-profiles/{vid}/samples/{idx}")
def api_delete_profile_sample(vid: int, idx: int):
    """Удалить один эталон; embedding профиля пересчитывается в worker по
    оставшимся эталонам/кластерам."""
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        if v is None:
            raise HTTPException(404)
        paths = list(v.sample_paths or [])
        if idx < 0 or idx >= len(paths):
            raise HTTPException(404, "Эталон отсутствует")
        removed = paths.pop(idx)
        v.sample_paths = paths
        s.commit()
    try:
        Path(removed).unlink(missing_ok=True)
    except OSError:
        pass
    try:
        from ..core.queue import enqueue_job
        enqueue_job("speaker", "mnema.worker.tasks.run_profile_reembed", vid)
    except Exception as e:  # noqa: BLE001 — удаление не роняется очередью
        log.warning("profile reembed enqueue failed (vid %s): %s", vid, e)
    return {"ok": True, "samples": len(paths)}


class ProfilePatch(BaseModel):
    employee_name: str | None = None
    employee_id: str | None = None
    position: str | None = None


@router.patch("/api/voice-profiles/{vid}")
def api_patch_profile(vid: int, body: ProfilePatch):
    """Правка реестра: ФИО/должность; переименование резоня в сегментах
    подтверждённых кластеров + освежение выгрузных протоколов."""
    new_name = None
    if body.employee_name is not None:
        try:
            new_name = normalize_name(body.employee_name, EMPLOYEE_NAME_MAX,
                                      field="voice_profile.employee_name")
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    touched_protocol_ids: list[int] = []
    with get_session() as s:
        v = s.get(VoiceProfile, vid)
        if v is None:
            raise HTTPException(404)
        old_name = v.employee_name
        if body.employee_name is not None:
            v.employee_name = new_name
        if body.employee_id is not None:
            v.employee_id = clip_str(body.employee_id.strip() or None,
                                     EMPLOYEE_ID_MAX,
                                     field="voice_profile.employee_id")
        if body.position is not None:
            v.position = clip_str(body.position.strip() or None, POSITION_MAX,
                                  field="voice_profile.position")
        name = v.employee_name
        if v.employee_name != old_name:
            reviews = s.scalars(select(ReviewRequest).where(
                ReviewRequest.candidate_profile_id == vid,
                ReviewRequest.status == "confirmed")).all()
            job_ids = {r.job_id for r in reviews}
            for r in reviews:
                for seg in s.scalars(select(Segment).where(
                        Segment.job_id == r.job_id,
                        Segment.speaker_id == r.cluster_label,
                        Segment.speaker_name == old_name)).all():
                    seg.speaker_name = name
                    seg.speaker_source = "voiceprint"
            if job_ids:
                touched_protocol_ids = s.scalars(select(Protocol.id).where(
                    Protocol.job_id.in_(job_ids))).all()
        s.commit()
    if touched_protocol_ids:
        try:
            from ..core.protocol_md import refresh_protocol
            for pid in touched_protocol_ids:
                refresh_protocol(pid)
        except Exception as e:  # noqa: BLE001 — выгрузки не критичны для правки
            log.warning("protocol refresh after rename failed (vid %s): %s",
                        vid, e)
    return {"ok": True, "employee_name": name}


@router.get("/api/voice-profiles/{vid}/clusters")
def api_profile_clusters(vid: int):
    """Кластеры человека (подтверждённые + ждущие уточнения) с фрагментами
    для прослушивания: audio + #t= (как в /reviews)."""
    with get_session() as s:
        if s.get(VoiceProfile, vid) is None:
            raise HTTPException(404)
        rows = s.scalars(select(ReviewRequest).where(
            ReviewRequest.candidate_profile_id == vid,
            ReviewRequest.status.in_(("confirmed", "pending")))
            .order_by(ReviewRequest.id.desc())).all()
        out = []
        for r in rows:
            job = s.get(Job, r.job_id)
            files = s.scalars(select(AudioFile).where(
                AudioFile.job_id == r.job_id,
                AudioFile.kind.in_(("wav", "mp3")))).all()
            by_kind = {f.kind: f for f in files if Path(f.path).exists()}
            picked = by_kind.get("wav") or by_kind.get("mp3")
            segs = s.scalars(select(Segment).where(
                Segment.job_id == r.job_id,
                Segment.speaker_id == r.cluster_label,
                Segment.excluded.is_(False)).order_by(Segment.t_start)).all()
            out.append({"review_id": r.id, "job_id": r.job_id,
                        "topic": job.topic if job else "",
                        "cluster_label": r.cluster_label, "status": r.status,
                        "answered_by": r.answered_by, "similarity": r.similarity,
                        "has_audio": picked is not None,
                        "audio_format": picked.kind if picked else None,
                        "segments": [{"t_start": round(seg.t_start, 2),
                                      "t_end": round(seg.t_end, 2),
                                      "text": (seg.text or "")[:160]}
                                     for seg in segs]})
        return out


@router.post("/api/voice-profiles/{vid}/reverify")
def api_reverify_profile(vid: int):
    """Ручной перезапуск распознавания для человека: пересобрать эталон из
    подтверждённых кластеров и заново опознать все его встречи (отработает
    в worker, там pyannote)."""
    if _profile_or_404(vid) is None:
        raise HTTPException(404)
    from ..core.queue import enqueue_job
    try:
        rq = enqueue_job("speaker", "mnema.worker.tasks.run_reverify_profile", vid)
    except Exception:  # noqa: BLE001 — если redis лёг, отказываем с честным ответом
        rq = None
    return {"ok": True, "queued": rq is not None}
