"""Бэкфилл эмбеддингов профилей из ранее подтверждённых кластеров.

Два подхода к узнаванию голоса дополняют друг друга:
1. запись с микрофона (POST /api/voice-profiles/{vid}/sample);
2. этот backfill: берём job'ы, где оператор уже ответил на review-request
   (confirmed с candidate_profile_id), считаем embedding кластера по записи
   встречи и усредняем между job'ами.

Запуск на сервере (в контейнере воркера, где есть pyannote + HF_TOKEN + wav):
    python -m mnema.core.speaker_backfill            # профилям без embedding
    python -m mnema.core.speaker_backfill --refresh  # и с embedding'ом
    python -m mnema.core.speaker_backfill --job 55   # затем rematch кластеров job'а
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import re
from pathlib import Path

from sqlalchemy import select

from .db import get_session
from .models import Job, ReviewRequest, Segment, SessionEvent, VoiceProfile

# Синтетические метки подкластеров: фраза, отрезанная фразовой резкой (-p) или
# расслоенная оператором строка (-x). Фрагмент чужой строки — не самостоятельная
# запись голоса: его эмбеддинг шумит и портит эталон (12.2026: пересборка
# эталонов после массовых review по коротким репликам оставила профили с
# одними -x/-p-источниками, и носители перестали узнаваться).
_SYNTH_LABEL_RE = re.compile(r"-(?:p|x)\d+$")


def is_fragment_cluster_label(label: str | None) -> bool:
    """Подкластер-фрагмент (-p — фразовая резка, -x — выделение сегмента
    оператором): не источник эталона голоса.

    Не путать с `speaker_match.is_synthetic_label`: там `-p`-подкластер —
    самостоятельный голос для маршрутизации review и tiny-skip, а `-x` к
    синтетическим не относится; здесь же оба вида отвергаются как шумные
    источники пересборки эталона."""
    return bool(label) and _SYNTH_LABEL_RE.search(str(label)) is not None


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def mean_embedding(vecs: list[list[float]]) -> list[float] | None:
    """Среднее по векторам одинаковой размерности с L2-нормализацией.

    Векторы другой размерности (легаси 32-D hash-stub'ы, появившиеся
    старым api-без-pyannote) пропускаются: `v[i]` по первому вектору
    уехал бы их в среднее и портил кеш эмбеддинга.

    Размерность выбирает общий `_modal_dimension` (та же семантика, что у
    centroid_from_embeddings): при равенстве частот — первая встреченная,
    а не max(set(...)), где порядок перебора зависел от хэша и tie-break
    разъезжался между прогонами."""
    if not vecs:
        return None
    from .speaker_match import _modal_dimension
    dim = _modal_dimension(vecs)
    if not dim:
        return None
    use = [v for v in vecs if v and len(v) == dim]
    return _l2_normalize([sum(v[i] for v in use) / len(use) for i in range(dim)])


def profile_backfill_sources(profile_id: int, max_jobs: int = 10) -> list[tuple[int, str]]:
    """(job_id, cluster_label) подтверждённых целых кластеров профиля.

    Ответы автомата (answered_by=voiceprint) исключаются — иначе backfill
    матчировал бы сам себя по ускорительной обратной связи. Синтетические
    фрагменты (`-p`/`-x`) тоже не источники: это отрезанные куски чужих
    строк, их эмбеддинги шумят и вытесняют настоящие записи (коротких
    review-ответов всегда больше по id, и без фильтра они срезали бы
    max_jobs целиком)."""
    with get_session() as s:
        rows = s.scalars(
            select(ReviewRequest)
            .where(ReviewRequest.candidate_profile_id == profile_id,
                   ReviewRequest.status == "confirmed",
                   ReviewRequest.answered_by != "voiceprint")
            .order_by(ReviewRequest.id.desc())
        ).all()
    seen: set[tuple[int, str]] = set()
    out: list[tuple[int, str]] = []
    for r in rows:
        if is_fragment_cluster_label(r.cluster_label):
            continue
        key = (r.job_id, r.cluster_label)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= max_jobs:
            break
    return out


def cluster_embedding_for(job_id: int, cluster: str) -> list[float] | None:
    """Embedding кластера по записи встречи (живой pyannote, не stub).

    Если в job'е сохранены turns диаризации, в embedding берутся только
    чистый подинтервал кластера (без наложения чужой речи)."""
    from .embedding import cluster_embedding as _cluster_embedding
    from .paths import job_paths as _job_paths
    wav = _job_paths(job_id)["wav"]
    if not wav.exists():
        return None
    with get_session() as s:
        job = s.get(Job, job_id)
        turns = job.diar_turns if job is not None else None
        segs = list(s.scalars(select(Segment).where(
            Segment.job_id == job_id,
            Segment.speaker_id == cluster,
            Segment.excluded.is_(False))).all())
    if not segs:
        return None
    return _cluster_embedding(wav, segs, turns=turns)


def backfill_profile_embeddings(refresh: bool = False, max_jobs: int = 10,
                                dry_run: bool = False) -> dict[int, str]:
    from .speaker import (_embedding_backend, compute_embedding_for_file,
                          profile_needs_reembed)
    if _embedding_backend() != "pyannote":
        raise RuntimeError(
            "embedding backend недоступен (нужен pyannote + HF_TOKEN) — "
            "запускайте backfill в контейнере worker'а, а не api")
    results: dict[int, str] = {}
    with get_session() as s:
        profiles = [(v.id, v.employee_name) for v in
                    s.scalars(select(VoiceProfile)).all()]
    for pid, name in profiles:
        # Легаси-профиль (32-D hash-stub / старая модель / пустой) лечим и без
        # --refresh: иначе он вечно сравнивается с 256-D векторами как 0.
        with get_session() as s:
            vp = s.get(VoiceProfile, pid)
            needs = vp is None or profile_needs_reembed(vp)
        if not needs and not refresh:
            results[pid] = f"{name}: skip (embedding есть)"
            continue
        vecs: list[list[float]] = []
        keys: list[str] = []
        samples = _profile_sample_paths(pid)
        for sp in samples:
            try:
                emb = compute_embedding_for_file(Path(sp))
                if emb:
                    vecs.append(_l2_normalize(emb))
                    keys.append(f"path:{sp}")
            except Exception:  # noqa: BLE001
                continue
        for job_id, cluster in profile_backfill_sources(pid, max_jobs):
            try:
                emb = cluster_embedding_for(job_id, cluster)
                if emb:
                    vecs.append(_l2_normalize(emb))
                    keys.append(f"job:{job_id}:{cluster}")
            except Exception:  # noqa: BLE001 — один плотный job не ронит всё
                continue
        if not vecs:
            results[pid] = f"{name}: нет подтверждённых кластеров с живым wav"
            continue
        if dry_run:
            results[pid] = f"{name}: найдено {len(vecs)} кластеров (dry-run)"
            continue
        mean = mean_embedding(vecs)
        with get_session() as s2:
            vp = s2.get(VoiceProfile, pid)
            if vp is None:
                continue
            _store_refs(vp, vecs, sources_keys=keys)
            vp.embedding = mean
            stats = dict(vp.match_stats or {})
            stats["backfill_clusters"] = len(vecs)
            vp.match_stats = stats
            s2.commit()
        results[pid] = f"{name}: embedding из {len(vecs)} кластеров"
    return results


def _profile_sample_paths(profile_id: int) -> list[str]:
    with get_session() as s:
        v = s.get(VoiceProfile, profile_id)
        return [p for p in ((v.sample_paths if v else None) or []) if Path(p).is_file()]


def _store_refs(vp: VoiceProfile, vecs: list[list[float]],
                sources_keys: list[str]) -> None:
    """Переписывает набор эталонов профиля (ref_embeddings) + match_stats.ref_sources.

    Каждый вектор — отдельный источник; матчинг (speaker.profile_similarity)
    идёт по max cosine по всем ref'ам, embedding — среднее кеш. Ключи
    ('job:<id>:<кластер>' / 'path:<файл>') сопоставлены ref'ам по позициям."""
    take = list(zip(sources_keys[-_REF_SET_MAX:], vecs[-_REF_SET_MAX:]))
    from .speaker import embedding_model
    vp.ref_embeddings = [v for _k, v in take]
    stats = dict(vp.match_stats or {})
    stats["ref_sources"] = list(sources_keys[-_REF_SET_MAX:])
    stats["embedding_model"] = embedding_model()
    vp.match_stats = stats
    sync_ref_cache(vp)


def append_ref(vp: VoiceProfile, emb: list[float], key: str) -> bool:
    """Добавить один эталон с ключом источника (False если такой уже есть).

    Существующий одиночный embedding мигрирует в сеть при первом
    дополнении; vp.embedding всегда — среднее по сети (читается
    match_cluster по старому). При смене модели/размерности старые ref'ы
    отбрасываются: смешение пространств даёт cosine ~0 или случайные совпадения."""
    from .speaker import embedding_model, profile_embedding_model
    current = embedding_model()
    stats = dict(vp.match_stats or {})
    stored = profile_embedding_model(vp)
    keys = [str(k) for k in (stats.get("ref_sources") or [])]
    if key in keys and not (stored and stored != current):
        return False
    refs = [list(x) for x in (vp.ref_embeddings or [])]
    model_changed = bool(stored and stored != current)
    if model_changed:
        refs, keys = [], []  # эталоны другой модели несовместимы
    # смешанные размерности (старый баг/легаси): оставляем только векторы
    # той же размерности, что и новый живой эталон
    if refs and not any(len(x) == len(emb) for x in refs):
        refs, keys = [], []
    elif refs and any(len(x) != len(emb) for x in refs):
        keep = [(r, k) for r, k in zip(refs, keys) if len(r) == len(emb)]
        refs = [r for r, _k in keep]
        keys = [k for _r, k in keep]
    if not refs:
        keys = []  # ref-set пуст — ключи несоответствующих legacy не значимы
        if not model_changed and vp.embedding and len(vp.embedding) == len(emb):
            refs = [list(vp.embedding)]  # migrate: одиночный вектор -> первый ref
            keys = ["legacy"]
        # иные размерности — легаси hash-stub (32-D) из старого api: в сеть
        # не идёт, живой вектор его заменяет
    refs.append(_l2_normalize(emb))
    keys.append(key)
    refs, keys = refs[-_REF_SET_MAX:], keys[-_REF_SET_MAX:]
    vp.ref_embeddings = refs
    stats["ref_sources"] = keys
    stats["embedding_model"] = current
    vp.match_stats = stats
    sync_ref_cache(vp)
    return True


def sync_ref_cache(vp: VoiceProfile) -> None:
    vp.embedding = mean_embedding(vp.ref_embeddings or []) or vp.embedding


_REF_SET_MAX = 24


def rematch_job(job_id: int) -> None:
    """Пере-матчинг кластеров job'а по новым эмбеддингам (_run_speaker сама
    закрывает pending review при verdict=auto). Если уточнений больше нет и
    job стоял в awaiting_review — возобновляем LLM-анализ."""
    # Аудит 12.2026: run_speaker переехал в core (слойка исправлена)
    from .speaker_match import run_speaker as _run_speaker
    _run_speaker(job_id)
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event="voiceprint_rematch",
                           detail="после backfill embedding-ов"))
        s.commit()
    from .pipeline import resume_after_reviews
    return resume_after_reviews(job_id)


def profile_repair_source_keys(s, v: VoiceProfile) -> list[str]:
    """Ключи ЖИВЫХ источников пересборки эталона: файлы записей с микрофона
    и job'ы подтверждённых оператором целых кластеров, чей wav ещё на диске.

    Легаси-вектор — цель ремонта, не источник: профиль без живых файлов
    пересобрать невозможно (записи съедены retention), и гонять для него
    repair вечно — пустой труд. Синтетические фрагменты (`-p`/`-x`) — не
    источники: их embedding шумит и портит эталон (см.
    profile_backfill_sources)."""
    keys: set[str] = set()
    for p in (v.sample_paths or []):
        try:
            if Path(str(p)).is_file():
                keys.add(f"path:{p}")
        except (TypeError, ValueError):
            continue
    from .paths import job_paths
    rows = s.execute(select(ReviewRequest.job_id, ReviewRequest.cluster_label)
                     .where(ReviewRequest.candidate_profile_id == v.id,
                            ReviewRequest.status == "confirmed",
                            ReviewRequest.answered_by != "voiceprint")).all()
    for job_id, cluster in rows:
        if is_fragment_cluster_label(cluster):
            continue
        try:
            wav = job_paths(int(job_id), ensure=False)["wav"]
        except (TypeError, ValueError):
            continue
        if wav.is_file():
            keys.add(f"job:{job_id}")
    return sorted(keys)


def request_profile_repair(force: bool = False) -> bool:
    """Maintenance: поставить repair, если есть несовместимые/пустые эталоны.

    Маркеры в match_stats (repair_requested_ts / repair_attempt_ts) не дают
    тику каждые 5 минут повторно ставить тяжёлую задачу. repair_failed_keys —
    снимок живых источников на момент неудачной попытки: пока к нему ничего не
    добавилось (новой записи/подтверждённого кластера), авто-repair профиль
    больше не трогает. Дефолт ставит метку repair_requested_ts только после
    успешной постановки: при недоступном redis следующий тик (5 мин)
    повторит попытку, а не ждёт VOICE_REPAIR_RETRY_HOURS. Возврат True, если
    задача поставлена."""
    from . import settings
    from .speaker import profile_needs_reembed
    if not force and not settings.get_bool("VOICE_AUTO_REPAIR", True):
        return False
    try:
        retry_h = float(settings.get("VOICE_REPAIR_RETRY_HOURS", "6") or 6)
    except ValueError:
        retry_h = 6.0
    now = dt.datetime.now(dt.timezone.utc)
    due: list[int] = []
    with get_session() as s:
        for v in s.scalars(select(VoiceProfile)).all():
            if not profile_needs_reembed(v):
                continue
            stats = dict(v.match_stats or {})
            # дешёвый debounce — ДО тяжёлого расчёта источников: вне окна
            # тик не должен каждый раз читать review_requests и stat()-ить файлы
            stamps = [stats.get(k) for k in ("repair_requested_ts",
                                             "repair_attempt_ts")]
            fresh = False
            for val in stamps:
                if not val:
                    continue
                try:
                    ts = dt.datetime.fromisoformat(str(val))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=dt.timezone.utc)
                    if (now - ts).total_seconds() < retry_h * 3600:
                        fresh = True
                        break
                except (TypeError, ValueError):
                    continue
            if fresh:
                continue
            current = profile_repair_source_keys(s, v)
            if not current:
                continue
            failed = stats.get("repair_failed_keys")
            if isinstance(failed, list) \
                    and set(current) <= {str(x) for x in failed}:
                continue  # источников не прибавилось с неудачной попытки
            due.append(v.id)
    if not due:
        return False
    from .queue import enqueue_job
    try:
        rq = enqueue_job("speaker", "mnema.worker.tasks.run_repair_profiles",
                         dedupe=True, dedupe_started=True)
    except Exception:  # noqa: BLE001 — maintenance не падает из-за redis
        return False
    if rq is None:
        return False
    with get_session() as s:
        for pid in due:
            v = s.get(VoiceProfile, pid)
            if v is None:
                continue
            stats = dict(v.match_stats or {})
            stats["repair_requested_ts"] = now.isoformat()
            v.match_stats = stats
        s.commit()
    return True


def pending_review_job_ids(limit: int = 20) -> list[int]:
    """Уникальные job'ы с pending-уточнениями (свежие первыми)."""
    with get_session() as s:
        rows = s.scalars(
            select(ReviewRequest.job_id)
            .where(ReviewRequest.status == "pending")
            .distinct()
            .order_by(ReviewRequest.job_id.desc())
            .limit(max(1, int(limit)))
        ).all()
    return [int(x) for x in rows]


def rematch_pending_jobs(limit: int = 20) -> list[int]:
    """Пере-матчить встречи с pending-уточнениями (после нового эталона).

    Возвращает список job_id, для которых rematch завершился без ошибки.
    Один плотный/удалённый job не роняет остальные."""
    import logging
    log = logging.getLogger("mnema.speaker")
    done: list[int] = []
    for job_id in pending_review_job_ids(limit=limit):
        try:
            rematch_job(job_id)
            done.append(job_id)
        except Exception as e:  # noqa: BLE001
            log.warning("rematch pending job %s failed: %s", job_id, e)
    return done


def profile_review_jobs(profile_id: int, max_jobs: int | None = None) -> list[int]:
    """Job'ы, где профиль подтверждён ответом оператора (первые свидетельства
    'это он') — зона перепроверки при ручной перепроверке."""
    with get_session() as s:
        rows = s.scalars(
            select(ReviewRequest.job_id)
            .where(ReviewRequest.candidate_profile_id == profile_id,
                   ReviewRequest.status == "confirmed")
            .order_by(ReviewRequest.id.desc())).all()
    out: list[int] = []
    for job_id in rows:
        if job_id not in out:
            out.append(job_id)
        if max_jobs is not None and len(out) >= max_jobs:
            break
    return out


def recompute_profile_embedding(profile_id: int) -> str:
    """Заново собрать эталон профиля: записи с микрофона + подтверждённые
    кластеры прошлых встреч (без автоматических ответов). Возвращает
    человеко-читаемый результат для журнальных событий."""
    from .speaker import _embedding_backend
    if _embedding_backend() != "pyannote":
        raise RuntimeError(
            "embedding backend недоступен (нужен pyannote) — "
            "перепроверку делает worker, а не api")
    from .speaker import compute_embedding_for_file
    with get_session() as s:
        v = s.get(VoiceProfile, profile_id)
        if v is None:
            return "профиль удалён"
        samples = [p for p in (v.sample_paths or []) if Path(p).is_file()]
    vecs: list[list[float]] = []
    keys: list[str] = []
    for p in samples:
        try:
            emb = compute_embedding_for_file(Path(p))
            if emb:
                vecs.append(_l2_normalize(emb))
                keys.append(f"path:{p}")
        except Exception:  # noqa: BLE001 — один плохой эталон не ронит всё
            continue
    n_clusters = 0
    for job_id, cluster in profile_backfill_sources(profile_id):
        try:
            emb = cluster_embedding_for(job_id, cluster)
            if emb:
                vecs.append(_l2_normalize(emb))
                keys.append(f"job:{job_id}:{cluster}")
                n_clusters += 1
        except Exception:  # noqa: BLE001
            continue
    if not vecs:
        return "нет источников эталона (эталонов и живых кластеров)"
    mean = mean_embedding(vecs)
    with get_session() as s2:
        vp = s2.get(VoiceProfile, profile_id)
        if vp is None:
            return "профиль удалён"
        vp.embedding = mean
        _store_refs(vp, vecs, sources_keys=keys)
        stats = dict(vp.match_stats or {})
        stats["backfill_clusters"] = n_clusters
        vp.match_stats = stats
        s2.commit()
    return f"эталон: {len(samples)} записей + {n_clusters} кластеров"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backfill voice profile embeddings")
    ap.add_argument("--refresh", action="store_true",
                    help="пересчитать и профили с embedding")
    ap.add_argument("--max-jobs", type=int, default=10)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--job", type=int, default=None,
                    help="после backfill сделать повторный voiceprint-матчинг для job")
    args = ap.parse_args(argv)
    res = backfill_profile_embeddings(refresh=args.refresh, max_jobs=args.max_jobs,
                                      dry_run=args.dry_run)
    for pid, text in res.items():
        print(f"[{pid}] {text}")
    if args.job:
        rematch_job(args.job)
        print(f"job {args.job}: voiceprint re-matched, auto-matches closed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
