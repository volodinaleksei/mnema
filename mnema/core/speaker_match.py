"""Voiceprint-матчинг (аудит 12.2026): run_speaker + phrase_resort.

Раньше `core/speaker.py` и `core/speaker_backfill.py` вызывали приватный
`_run_speaker` из worker.tasks — core зависел от worker. Здесь общая
логика в core; worker.tasks оставляет тонкие алиасы для своих вызовов.
"""
from __future__ import annotations

import datetime as dt
import math
import re
import tempfile
from pathlib import Path

from sqlalchemy import delete, select

from . import settings
from .coalesce import (min_part_coverage, split_parts_by_turns,
                       word_split_enabled)
from .db import get_session
from .diarize import TurnTimeline
from .embedding import cluster_embedding
from .log_setup import setup_logging
from .models import Job, ReviewRequest, Segment, SessionEvent, VoiceProfile
from .paths import job_paths
from .speaker import (answered_cluster_name, apply_cluster_name,
                      compute_embedding_for_file, cosine, match_cluster)
from .vad import extract_wav_slice

log = setup_logging("speaker")


def overlap_ratio_min() -> float:
    """Доля доминантного говорящего, помечающая сегмент смешанным (overlap).
    Единый источник — embedding.overlap_ratio_min (одна настройка на оба пути)."""
    from .embedding import overlap_ratio_min as _ratio
    return _ratio()


def speaker_merge_cos() -> float:
    """Порог слияния кластеров одного голоса (cosine центроидов); 0 — выкл."""
    try:
        return float(settings.get("SPEAKER_MERGE_COS", "0.75") or 0.75)
    except ValueError:
        return 0.75


def speaker_min_review_s() -> float:
    """Кластеры короче этого (чистые секунды) не выносим на уточнение."""
    try:
        return float(settings.get("SPEAKER_MIN_REVIEW_S", "4") or 4)
    except ValueError:
        return 4.0


_SYNTHETIC_LABEL_RE = re.compile(r"-p\d+$")


def is_synthetic_label(label: str | None) -> bool:
    """Метка подкластера, созданного фразовой резкой (`base-p<seg_id>`).

    Такой кластер — отдельный голос, выделенный внутри одной строки, а не
    мелкий обрывок/шум. Поэтому tiny-skip (SPEAKER_MIN_REVIEW_S) к нему не
    применяется: даже короткая вставка чужого человека должна попасть в
    вопрос оператору, иначе второй голос молча получит синтетическую метку.
    Для источников эталона см. speaker_backfill.is_fragment_cluster_label
    (там отвергаются и `-x`, и `-p`)."""
    return bool(label) and _SYNTHETIC_LABEL_RE.search(label) is not None


def _find_review(s, job_id: int, label: str):
    existing = s.scalars(select(ReviewRequest).where(
        ReviewRequest.job_id == job_id,
        ReviewRequest.cluster_label == label,
        ReviewRequest.status == "pending")).first()
    if existing is None:
        existing = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == job_id,
            ReviewRequest.cluster_label == label,
            ReviewRequest.status.in_(("confirmed", "excluded",
                                      "superseded", "mixed", "skipped")))).first()
    return existing


def complete_linkage_groups(labels: list[str], sim, threshold: float
                            ) -> dict[str, list[str]]:
    """Группировка кластеров complete-linkage: две группы сливаются, только
    если КАЖДАЯ пара их членов имеет sim >= threshold.

    Single-linkage (union-find по парам) склеивал цепочки A~B~C даже при
    низком cos(A,C): два разных человека получали одно имя. Здесь группа
    растёт лишь при совместимости со всеми участниками. Возвращает
    {представитель: [метки]} (представитель — первая метка группы).
    """
    groups: list[list[str]] = [[l] for l in labels]
    while True:
        best = None  # (min_sim, i, j)
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                m = min(sim(a, b) for a in groups[i] for b in groups[j])
                if m >= threshold and (best is None or m > best[0]):
                    best = (m, i, j)
        if best is None:
            break
        _m, i, j = best
        groups[i] = groups[i] + groups[j]
        del groups[j]
    return {g[0]: g for g in groups}


def _merge_similar_clusters(s, job_id, segs, by_cluster, centroids, locked,
                            turns):
    """Слить кластеры с близкими центроидами (cosine >= SPEAKER_MERGE_COS).

    pyannote часто делит одного человека на несколько кластеров; короткие
    кластеры дают шумный embedding и уходят на уточнение. Слияние до матчинга
    уменьшает и число review, и риск разных имён у одного голоса.
    """
    threshold = speaker_merge_cos()
    if threshold <= 0:
        return by_cluster, centroids, turns
    labels = [l for l in centroids if l not in locked and centroids.get(l)]
    if len(labels) < 2:
        return by_cluster, centroids, turns
    groups = complete_linkage_groups(
        labels, lambda a, b: cosine(centroids[a], centroids[b]), threshold)

    def _dur(lbl: str) -> float:
        return sum(max(0.0, float(x.t_end or 0) - float(x.t_start or 0))
                   for x in by_cluster.get(lbl, []))

    merge_map: dict[str, str] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        rep = max(members, key=_dur)
        acc = [0.0] * len(centroids[rep])
        for l in members:
            c = centroids[l]
            if len(c) != len(acc):
                continue
            d = _dur(l) or 1.0
            for i in range(len(acc)):
                acc[i] += c[i] * d
        norm = math.sqrt(sum(x * x for x in acc)) or 1.0
        centroids[rep] = [x / norm for x in acc]
        for l in members:
            if l != rep:
                merge_map[l] = rep
                centroids.pop(l, None)
    if not merge_map:
        return by_cluster, centroids, turns

    for seg in segs:
        rep = merge_map.get(seg.diar_label or "unknown")
        if rep:
            seg.speaker_id = rep
            seg.diar_label = rep
    if turns:
        turns = [[t[0], t[1], merge_map.get(t[2], t[2])] for t in turns]
    for l in merge_map:
        # pending-вопросы сняты; auto-подтверждённые (voiceprint) заявки
        # отброшенной метки тоже закрываем — иначе осиротевшая confirmed-заявка
        # с меткой, которой больше нет, зависала в журнале. Ответы человека
        # (answered_by != voiceprint) сюда не попадают: locked-кластеры в
        # слиянии не участвуют.
        for rv in s.scalars(select(ReviewRequest).where(
                ReviewRequest.job_id == job_id,
                ReviewRequest.cluster_label == l)).all():
            if rv.status == "pending" or rv.answered_by == "voiceprint":
                rv.status = "superseded"
                rv.answered_by = "voiceprint"
                rv.answered_ts = dt.datetime.now(dt.timezone.utc)
    new_by: dict[str, list] = {}
    for seg in segs:
        new_by.setdefault(seg.diar_label or "unknown", []).append(seg)
    s.add(SessionEvent(job_id=job_id, event="diar_merge",
                       detail=f"кластеров объединено: {len(merge_map)}"))
    return new_by, centroids, turns


def _build_centroids(s, job_id: int, wav: Path,
                     locked_labels: set[str]) -> tuple[dict, dict, list | None]:
    """pass 1 run_speaker: центроиды кластеров по diar-меткам + слияние
    похожих кластеров. Общая для run_speaker и resort_backfill (H3):
    backfill повторяет только этот дешёвый проход, диаризация не запускается.
    Пишет job.diar_turns при слиянии. Возвращает (by_cluster, centroids, turns)."""
    job = s.get(Job, job_id)
    turns = job.diar_turns if job is not None else None
    # Исключённые оператором фрагменты не участвуют ни в центроидах, ни в
    # переразбиении (аудит 12.2026): на rematch их аудио иначе портило
    # эмбеддинг кластера, а pass-2 перезаписывал отметку исключения.
    segs = s.scalars(select(Segment).where(
        Segment.job_id == job_id,
        Segment.excluded.is_(False)).order_by(Segment.t_start)).all()
    by_cluster: dict[str, list] = {}
    for seg in segs:
        by_cluster.setdefault(seg.diar_label or "unknown", []).append(seg)

    centroids: dict[str, list[float] | None] = {}
    for label, cl in by_cluster.items():
        existing = _find_review(s, job_id, label)
        if (existing is not None and existing.status == "confirmed"
                and existing.answered_by not in (None, "voiceprint")):
            locked_labels.add(label)
        clean = [x for x in cl
                 if x.speaker_source not in ("multi_voice", "voice_mix",
                                             "voice_skip")]
        centroids[label] = cluster_embedding(wav, clean, turns=turns)

    # переразбиение диаризации: похожие кластеры одного голоса сливаем
    by_cluster, centroids, turns = _merge_similar_clusters(
        s, job_id, segs, by_cluster, centroids, locked_labels, turns)
    if job is not None and turns is not None:
        job.diar_turns = turns
    return by_cluster, centroids, turns


def run_speaker(job_id: int) -> None:
    """Embedding кластеров + матчинг + review заполнение.

    V5: кластеры с ответом оператора (confirmed не автоматом) — замочены:
    повторный матчинг (rematch после backfill) не переходит в них имена.
    multi_voice сегменты (наложение двух голосов) в embedding не берутся."""
    from ..core.speaker import match_cluster
    p = job_paths(job_id)
    wav = p["wav"]
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event="voiceprint_start"))
        s.commit()
    locked_labels: set[str] = set()
    with get_session() as s:
        by_cluster, centroids, turns = _build_centroids(
            s, job_id, wav, locked_labels)

        min_review_s = speaker_min_review_s()
        # pass 2: матчинг/имена/review по (объединённым) кластерам
        for label, cl in by_cluster.items():
            from datetime import datetime, timezone
            from ..core.models import ReviewRequest
            existing = _find_review(s, job_id, label)
            operator_locked = (existing is not None
                               and existing.status == "confirmed"
                               and existing.answered_by not in (None, "voiceprint"))
            clean = [x for x in cl
                     if x.speaker_source not in ("multi_voice", "voice_mix",
                                                 "voice_skip")]
            cluster_dur = sum(
                max(0.0, float(x.t_end or 0) - float(x.t_start or 0))
                for x in clean)
            # синтетический кластер из фразовой резки — реальный второй голос;
            # tiny-skip для него не действует (см. is_synthetic_label)
            tiny = (min_review_s > 0 and cluster_dur < min_review_s
                    and not is_synthetic_label(label))
            embedding = centroids.get(label)
            verdict, profile, sim = (match_cluster(embedding) if embedding
                                     else ("unresolved", None, 0.0))
            if tiny and verdict != "auto":
                # мелкий обрывок (шум/короткая вставка) не выносим оператору.
                # Только auto (порог + отрыв) даёт имя; hint на коротком
                # фрагменте не повышаем до auto — он обходил SPEAKER_MARGIN
                # и тихо приписывал чужую реплику сотруднику. Остаётся
                # безымянным без review.
                verdict = "unresolved"
                profile = None
            if operator_locked:
                locked_labels.add(label)
                # ответ человека вернее любого нового вердикта; на
                # пересозданных run_prep сегментах имя из ответа
                # восстанавливаем (иначе после переработки встречи
                # подтверждённый кластер снова становился безымянным)
                apply_cluster_name(s, job_id, label,
                                   answered_cluster_name(s, existing))
                s.commit()
                continue
            for seg in cl:
                if seg.speaker_source in ("voice_mix", "voice_skip"):
                    # оператор сказал: микс двух голосов или пропускаем —
                    # имя не присваиваем, в embedding не берём,
                    # на review больше не выносим
                    seg.needs_review = False
                    seg.speaker_name = None  # hint-имя до пометки: два голоса, нюды
                    continue
                if seg.speaker_source == "multi_voice":
                    # в фрагменте два голоса: имя не присваиваем, в embedding
                    # он без того не берётся — только flag для стенограммы
                    seg.needs_review = True
                    continue
                if verdict == "auto" and profile:
                    seg.speaker_name = profile.employee_name
                    seg.speaker_source = "voiceprint"
                    seg.needs_review = False
                elif verdict == "hint" and profile:
                    seg.speaker_name = profile.employee_name
                    seg.speaker_source = "voiceprint"
                    seg.needs_review = True
                else:
                    seg.speaker_name = None
                    seg.speaker_source = "unresolved"
                    seg.needs_review = True
                if tiny:
                    seg.needs_review = False
            auto = verdict == "auto" and profile is not None
            if existing is not None:
                if existing.status == "pending":
                    if tiny and not auto:
                        existing.status = "superseded"
                        existing.answered_by = "voiceprint"
                        existing.answered_ts = datetime.now(timezone.utc)
                    else:
                        if profile is not None:
                            existing.candidate_profile_id = profile.id
                        existing.similarity = sim
                        if auto:
                            existing.status = "confirmed"
                            existing.answered_by = "voiceprint"
                            existing.answered_ts = datetime.now(timezone.utc)
                            _bump_auto_confirmed(s, profile)
                elif (existing.status == "confirmed"
                      and existing.answered_by == "voiceprint" and not auto):
                    # подтверждение прошлого автопрогона: перематчинг (свежий
                    # центроид после backfill/резки) больше не подтверждает
                    # кластер — заявка открывается обратно. Оставленная
                    # confirmed делала review_requests_resolved истинной, и
                    # job молча уходил в done с безымянными сегментами
                    if tiny:
                        existing.status = "superseded"
                        existing.answered_ts = datetime.now(timezone.utc)
                    else:
                        existing.status = "pending"
                        existing.answered_by = None
                        existing.answered_ts = None
                        if profile is not None:
                            existing.candidate_profile_id = profile.id
                        existing.similarity = sim
            elif not (tiny and not auto):
                rv = ReviewRequest(job_id=job_id, cluster_label=label,
                                   candidate_profile_id=(profile.id if verdict in ("auto", "hint") and profile else None),
                                   similarity=sim,
                                   status="confirmed" if auto else "pending",
                                   answered_by="voiceprint" if auto else None,
                                   answered_ts=datetime.now(timezone.utc) if auto else None)
                s.add(rv)
                if auto:
                    _bump_auto_confirmed(s, profile)
            s.commit()
    _resort_pass(job_id, wav, centroids, locked_labels)
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event="voiceprint_done"))
        s.commit()


def _asr_committed(s, job_id: int) -> bool:
    """H3: asr_json коммитит ПАРАЛЛЕЛЬНАЯ asr-ветка тем же коммитом, что и
    событие asr_done (tasks.run_asr_text). Наличие события — точный признак,
    что resort увидит полный asr_json, а не его часть."""
    return s.scalar(select(SessionEvent.id).where(
        SessionEvent.job_id == job_id,
        SessionEvent.event == "asr_done").limit(1)) is not None


def _resort_pass(job_id: int, wav: Path, centroids: dict,
                 locked_labels: set[str]) -> bool:
    """phrase_resort одной свежей сессией; общий хвост run_speaker и
    resort_backfill (H3). Если asr-ветка ещё не закоммитила asr_json —
    resort откладывается: ставится событие phrase_resort_wait, повторный
    прогон делает задача run_phrase_backfill (после asr_done, до run_join).

    Возвращает True только если проход реально выполнен и закоммичен
    (нужно backfill'у, чтобы не снимать wait-событие при отложенном/сбойном
    resort)."""
    from ..core.db import get_session as _gs
    with _gs() as s:
        if not _asr_committed(s, job_id):
            s.add(SessionEvent(
                job_id=job_id, event="phrase_resort_wait",
                detail="speaker-ветка обогнала asr: resort отложен до "
                       "backfill-прохода после asr_done"))
            s.commit()
            return False
        try:
            n = phrase_resort(s, job_id, wav, list(s.scalars(select(Segment).where(
                Segment.job_id == job_id).order_by(Segment.t_start)).all()),
                centroids, locked_labels)
            if n:
                s.add(SessionEvent(job_id=job_id, event="phrase_resort",
                                   detail=f"фраз перенесено в другие кластеры: {n}"))
                # кластер без фрагментов (все фразы утохли) не должен вечно
                # держать job в awaiting_review
                supersede_empty_reviews(s, job_id)
        except Exception as e:  # noqa: BLE001 — resort не ронит speaker-этап
            log.warning("phrase_resort failed (%r) — skip", e)
            s.rollback()  # не коммитить половину переносов/новых Segment
            return False
        s.commit()
        return True


def resort_backfill(job_id: int) -> None:
    """H3: повторный phrase_resort, если speaker-ветка обогнала asr
    (см. _resort_pass): run_phrase_backfill ставится после asr_done и
    ДО run_join, чтобы переносы фраз попали в стенограмму/протокол.

    Центроиды и замочки пересобираются той же pass-1 логикой, что и в
    run_speaker (диаризация НЕ повторяется — дорогая на GPU). Гарды:
    job должен быть в processing; без wait-события — no-op (первый проход
    уже сделал resort). Ошибки не роняют job: resort — улучшение качества,
    базовые данные уже записаны."""
    with get_session() as s:
        job = s.get(Job, job_id)
        if job is None or job.status != "processing":
            log.info("phrase backfill %s: job в статусе %s — пропущено",
                     job_id, job.status if job else "нет job")
            return
        wait = s.scalar(select(SessionEvent.id).where(
            SessionEvent.job_id == job_id,
            SessionEvent.event == "phrase_resort_wait").limit(1))
        if wait is None:
            return  # первый проход отработал штатно
    p = job_paths(job_id)
    locked_labels: set[str] = set()
    with get_session() as s:
        _, centroids, _turns = _build_centroids(s, job_id, p["wav"],
                                                locked_labels)
    log.info("phrase backfill %s: повторный resort после asr_done", job_id)
    if not _resort_pass(job_id, p["wav"], centroids, locked_labels):
        # resort отложен (asr ещё не готов) или упал — wait-сигнал оставляем:
        # повторный backfill должен иметь шанс отработать
        return
    # one-shot (аудит 12.2026): wait-событие отработало — убираем, иначе
    # повторный enqueue backfill повторял resort (лишние embeddings)
    with get_session() as s:
        s.execute(delete(SessionEvent).where(
            SessionEvent.job_id == job_id,
            SessionEvent.event == "phrase_resort_wait"))
        s.commit()


def _bump_auto_confirmed(s, profile) -> None:
    """Инкремент статистики в ПРИВЯЗАННОМ к текущей сессии профиле.

    match_cluster отдаёт VoiceProfile из закрытой сессии; запись в него
    терялась при commit."""
    if profile is None:
        return
    attached = s.get(VoiceProfile, profile.id)
    if attached is None:
        return
    stats = dict(attached.match_stats or {})
    stats["auto_confirmed"] = stats.get("auto_confirmed", 0) + 1
    attached.match_stats = stats


def ensure_diar_failed_reviews(s, job_id: int) -> int:
    """Pending review-request на каждый кластер, оставшийся без имени.

    Вызывается, когда диаризация недоступна/сорвалась (turns=None): voiceprint
    в этом случае не запускается (один общий кластер схлопнул бы все голоса),
    поэтому единственный путь к именам — вопрос оператору. Без заявки
    run_join видит «pending review нет» и публикует «Голос SPEAKER_UNKNOWN».

    Идемпотентно: заявка по (job_id, cluster_label) любого статуса — не дубль
    (повторный прогон после сбоя не плодит вопросы). voice_mix оператора не
    трогаем: он уже решён человеком."""
    labels: set[str] = set()
    for seg in s.scalars(select(Segment).where(
            Segment.job_id == job_id,
            Segment.needs_review.is_(True))).all():
        if seg.speaker_source in ("voice_mix", "voice_skip"):
            continue
        label = seg.diar_label or seg.speaker_id
        if label:
            labels.add(label)
    created = 0
    for label in sorted(labels):
        dup = s.scalars(select(ReviewRequest.id).where(
            ReviewRequest.job_id == job_id,
            ReviewRequest.cluster_label == label)).first()
        if dup is not None:
            continue
        s.add(ReviewRequest(job_id=job_id, cluster_label=label,
                            status="pending"))
        created += 1
    return created


def supersede_empty_reviews(s, job_id: int, all_labels: bool = False) -> int:
    """Закрывает pending review-request кластеров без сегментов (после resort).

    По умолчанию — только синтетические подкластеры (метка с дефисом:
    -x<id>/< -p<id>): обычные pyannote-метки не должны исчезать без оператора.
    all_labels=True — после полной повторной диаризации: метки могли
    смениться, и вопрос про несуществующий кластер надо закрыть."""
    n = 0
    for rv in s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == job_id,
            ReviewRequest.status == "pending")).all():
        if not rv.cluster_label:
            continue
        if not all_labels and "-" not in rv.cluster_label:
            continue
        left = s.scalars(select(Segment.id).where(
            Segment.job_id == job_id,
            Segment.speaker_id == rv.cluster_label)).first()
        if left is None:
            rv.status = "superseded"
            rv.answered_by = "voiceprint"
            rv.answered_ts = dt.datetime.now(dt.timezone.utc)
            n += 1
    return n


def phrase_verify_min_s() -> float:
    try:
        return float(settings.get("PHRASE_VERIFY_MIN_S", "1.0") or 1.0)
    except ValueError:
        return 1.0


def phrase_keep_cos() -> float:
    try:
        return float(settings.get("PHRASE_KEEP_COS", "0.30") or 0.30)
    except ValueError:
        return 0.30


def phrase_match_cos() -> float:
    try:
        return float(settings.get("PHRASE_MATCH_COS", "0.45") or 0.45)
    except ValueError:
        return 0.45


def phrase_new_cos() -> float:
    """Макс. cos с базой, при котором фраза может стать новым кластером.

    Ниже keep (0.30), но выше 0: лёгкая вариация голоса/канала (cos 0.15–0.30)
    остаётся в базовом кластере, а не плодит синтетические подкластеры."""
    try:
        return max(0.0, float(settings.get("PHRASE_NEW_COS", "0.15") or 0.15))
    except ValueError:
        return 0.15


def phrase_classify_margin() -> float:
    """Минимальный отрыв чужого центроида от своего при переносе фразы.

    Перенос только при уверенном перевесе: без отрыва два похожих голоса в
    реестре вырывали бы друг у друга короткие фразы туда-сюда."""
    try:
        return max(0.0, float(settings.get("PHRASE_CLASSIFY_MARGIN", "0.10") or 0.10))
    except ValueError:
        return 0.10


def apply_turn_edits(turns: list, edits: list[tuple[float, float, str, str]]) -> list:
    """Фразы, перенесённые resort, отпечатываются в turns: в окне [w0,w1)
    часть turn'а с меткой from_lbl заменяется на new_lbl, остальные turns и
    чужие (не from_lbl) перекрытия не трогаются. Возврат новый список
    [t0, t1, label] без нулевых кусочков."""
    out: list = []
    for t in turns or []:
        try:
            pieces = [(float(t[0]), float(t[1]), t[2])]
        except (TypeError, ValueError, IndexError):
            out.append(t if isinstance(t, list) else list(t))
            continue
        for w0, w1, new_lbl, from_lbl in edits:
            nxt: list[tuple[float, float, str]] = []
            for a, b, l in pieces:
                if l != from_lbl or b <= w0 or a >= w1:
                    nxt.append((a, b, l))
                    continue
                if a < w0:
                    nxt.append((a, w0, l))
                nxt.append((max(a, w0), min(b, w1), new_lbl))
                if b > w1:
                    nxt.append((w1, b, l))
            pieces = nxt
        out.extend([[a, b, l] for a, b, l in pieces if b - a > 1e-9])
    return out


def _modal_dimension(vecs: list[list[float]]) -> int:
    """Самая частая размерность векторов; при равенстве — первая встреченная."""
    counts: dict[int, int] = {}
    order: list[int] = []
    for v in vecs:
        if not v:
            continue
        d = len(v)
        if d not in counts:
            order.append(d)
        counts[d] = counts.get(d, 0) + 1
    if not counts:
        return 0
    best = max(counts.values())
    for d in order:
        if counts[d] == best:
            return d
    return 0


def centroid_from_embeddings(vecs: list[list[float]]) -> list[float] | None:
    """Средний вектор эмбеддингов одной (модальной) размерности.

    В phrase_resort центроид нового кластера собирается из эмбеддингов фраз;
    после смены модели/легаси-векторов размерности могут не совпадать, и
    наивная арифметика `range(len(vecs[0]))` падала IndexError на коротком
    векторе. Берём самую частую размерность (при равенстве — первую), чужие
    размерности отбрасываем. None — валидных векторов нет."""
    dim = _modal_dimension(vecs)
    chosen = [v for v in vecs if v and len(v) == dim]
    if not chosen:
        return None
    n = len(chosen)
    return [sum(v[k] for v in chosen) / n for k in range(dim)]


def phrase_resort(s, job_id: int, wav: Path, segs: list,
                   centroids: dict, locked: set[str]) -> int:
    """A: фразы (части asr_json), звучащие не как говорящий кластера,
    переносятся в собственный/подошедший кластер.

    Pyannote протягивает короткие вставки (1-2 c) внутри окна 10 s и кладет всю
    VAD-строку на один кластер (job 22: '... Доброго дня' второго человека
    под именем докладчика). Таймстампы ASR-частей дают возможность
    'дослушать' каждую фразу отдельно: эмбеддинг фразы и сравнение с
    центроидами всех кластеров. Костыли без встроенных эмбеддингов:
    no-op при отсутствии pyannote (compute_embedding_for_file -> None).

    Возвращает число созданных дополнительных строк. Замоченные
    оператором кластеры (locked) и voice_mix не трогаем. multi_voice строки
    обрабатываются: после разбивки на одноголосые куски flag смешения
    снимается (если покрытие якоря больше не смешанное)."""
    if not settings.get_bool("PHRASE_VERIFY", True):
        return 0
    import tempfile
    from ..core.speaker import cosine, match_cluster, compute_embedding_for_file
    from ..core.vad import extract_wav_slice
    from ..core.coalesce import (_num as _part_num, min_part_coverage,
                                 split_parts_by_turns, word_split_enabled)
    from ..core.diarize import TurnTimeline

    keep, match_min, new_min = (phrase_keep_cos(), phrase_match_cos(),
                                phrase_new_cos())
    classify_margin = phrase_classify_margin()
    min_review_s = speaker_min_review_s()
    min_s = phrase_verify_min_s()
    known_labels = set(centroids)
    job0 = s.get(Job, job_id)
    turns0 = job0.diar_turns if job0 is not None else None
    tl = TurnTimeline(turns0) if turns0 else None
    min_cov = min_part_coverage()
    words_on = word_split_enabled() and tl is not None

    def phrase_emb(t0: float, t1: float):
        with tempfile.NamedTemporaryFile(suffix=".wav") as tf:
            extract_wav_slice(wav, t0, t1, Path(tf.name))
            return compute_embedding_for_file(Path(tf.name))

    match_memo: dict[str, tuple] = {}

    def match_for(label: str):
        """match_cluster центроида один раз на кластер (memo): name_for и
        ensure_review иначе перематчили бы одну метру на каждую фразу —
        по полному проходу cosine по реестру на каждое перенесённое слово."""
        if label not in match_memo:
            cen = centroids.get(label)
            match_memo[label] = (match_cluster(cen) if cen
                                 else ("unresolved", None, 0.0))
        return match_memo[label]

    def classify(part_emb: list[float], base: str) -> str | None:
        """Кластер фразы: свой при cs>=keep; иначе — подошедший чужой
        (cs>=match_min и с отрывом от своего); None если ни на кого не похожа."""
        cs = cosine(part_emb, centroids[base])
        if cs >= keep:
            return base
        best, best_cs = None, cs
        for lbl, cen in centroids.items():
            if lbl == base or not cen:
                continue
            sim = cosine(part_emb, cen)
            if sim >= match_min and sim > best_cs + classify_margin:
                best, best_cs = lbl, sim
        return best

    def name_for(label: str) -> tuple[str | None, str, bool]:
        """Имя кластера: (имя, source, hint). Уже присвоенное (матчинг/main
        цикл/ответ оператора) — из name_map; иначе — матчинг центроида.
        hint=True означает «кандидат, а не подтверждение»: строка должна
        остаться на уточнении (как в основном цикле run_speaker)."""
        if label in name_map:
            return name_map[label]
        verdict, profile, _sim = match_for(label)
        if profile and verdict in ("auto", "hint"):
            return profile.employee_name, "voiceprint", verdict == "hint"
        return None, "unresolved", False

    def needs_review_for(label: str, dur: float, source: str,
                         hint: bool = False) -> bool:
        """Флаг уточнения для строки кластера.

        Подтверждённое voiceprint-имя (auto) уточнения не требует; hint —
        требует, как и в run_speaker (раньше любой voiceprint гасил флаг,
        и перенесённые фразы по кандидату принимались молча).
        Синтетический подкластер (`base-p<id>`) — выделенный при резке второй
        голос, его нельзя подавлять tiny-skip'ом даже при короткой вставке.
        Для обычных кластеров действует прежний порог SPEAKER_MIN_REVIEW_S."""
        if source == "voiceprint" and not hint:
            return False
        return (is_synthetic_label(label)
                or not (min_review_s > 0 and dur < min_review_s))

    def ensure_review(label: str, dur: float = 0.0) -> None:
        """Review-request для нового кластера, как для нераспознанных голосов;
        кластеры из main цикла свои уже получили.

        Синтетические подкластеры фразовой резки (`base-p<id>`) — отдельный
        голос, а не обрывок: их выносим оператору всегда, независимо от
        длительности (tiny-skip только для существующих/шумовых кластеров)."""
        if label in known_labels:
            return
        if (min_review_s > 0 and dur < min_review_s
                and not is_synthetic_label(label)):
            return  # мелкий обрывок не выносим оператору
        dup = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == job_id,
            ReviewRequest.cluster_label == label)).first()
        if dup is not None:
            return
        verdict, profile, sim = match_for(label)
        auto = verdict == "auto" and profile is not None
        s.add(ReviewRequest(
            job_id=job_id, cluster_label=label,
            candidate_profile_id=(profile.id if profile else None),
            similarity=sim,
            status="confirmed" if auto else "pending",
            answered_by="voiceprint" if auto else None,
            answered_ts=dt.datetime.now(dt.timezone.utc) if auto else None))

    def join_parts(grp: list[dict]) -> str:
        return " ".join((p.get("t") or "").strip() for p in grp).strip()

    name_map: dict[str, tuple[str | None, str, bool]] = {}
    for seg in segs:
        lbl = seg.diar_label or seg.speaker_id
        if lbl and seg.speaker_name and lbl not in name_map:
            # флаг hint наследуем от строки: needs_review у неё и есть
            # решение основного цикла (auto -> False, hint -> True)
            name_map[lbl] = (seg.speaker_name,
                             seg.speaker_source or "voiceprint",
                             bool(seg.needs_review))

    created = 0
    turn_edits: list[tuple[float, float, str, str]] = []
    for seg in segs:
        if seg.excluded or seg.speaker_source in ("voice_mix", "voice_skip"):
            continue
        base = seg.diar_label or seg.speaker_id
        if not base or base in locked or not centroids.get(base):
            continue
        parts = [p for p in (seg.asr_json or [])
                 if (p.get("t") or "").strip()
                 and _part_num(p.get("s")) is not None
                 and _part_num(p.get("e")) is not None]
        if words_on:
            parts = split_parts_by_turns(parts, tl, min_cov)
        if len(parts) < 2:
            # A standalone short utterance has no reliable embedding, but its
            # diarization turn can still correct a VAD segment assigned to the
            # preceding speaker.
            if len(parts) == 1 and tl is not None:
                part = parts[0]
                dl, dr = tl.dominant(float(part["s"]), float(part["e"]))
                if dl and dl != base and dr >= min_cov:
                    name, source, hint = name_for(dl)
                    seg.speaker_id = dl
                    seg.diar_label = dl
                    seg.speaker_name = name
                    seg.speaker_source = source
                    dur = float(part["e"]) - float(part["s"])
                    seg.needs_review = needs_review_for(dl, dur, source, hint)
                    ensure_review(dl, dur)
            continue
        # ключ — индекс части, не id(p): CPython может переиспользовать
        # адрес освободившихся dict'ов в двух строках (хрупкий контракт)
        emb_cache: dict[int, list[float] | None] = {}
        for i, p in enumerate(parts):
            if float(p["e"]) - float(p["s"]) >= min_s:
                emb_cache[i] = phrase_emb(float(p["s"]), float(p["e"]))
        labels: list[str] = []
        for i, p in enumerate(parts):
            e = emb_cache.get(i)
            if e is None:
                # короткую фразу не дослушиваем: верим диаризации, если её
                # покрытие уверенное; иначе остаётся база (как раньше)
                lbl = base
                if tl is not None:
                    dl, dr = tl.dominant(float(p["s"]), float(p["e"]))
                    if dl and dr >= min_cov:
                        lbl = dl
                labels.append(lbl)
                continue
            lbl = classify(e, base)
            if lbl is None:
                if cosine(e, centroids[base]) >= new_min:
                    # не «новый голос», а шумная/каналовая вариация своего же
                    # кластера: не создаём синтетический подкластер
                    lbl = base
                elif tl is not None:
                    # двух разных нераспознанных голосов в одной строке нельзя
                    # сводить в один синтетический кластер: diar уже различила
                    # их метки, сохраняем её вместо общего base-p<id>
                    dl, dr = tl.dominant(float(p["s"]), float(p["e"]))
                    if dl and dl != base and dr >= min_cov:
                        lbl = dl
            labels.append(lbl or f"{base}-p{seg.id}")
        if len(set(labels)) <= 1:
            continue
        grouped: list[tuple[str, list[tuple[int, dict]]]] = []
        cur_lbl = None
        cur: list[tuple[int, dict]] = []
        for i, (p, lbl) in enumerate(zip(parts, labels)):
            if cur_lbl is None:
                cur_lbl = lbl
            if lbl == cur_lbl:
                cur.append((i, p))
            else:
                grouped.append((cur_lbl, cur))
                cur_lbl, cur = lbl, [(i, p)]
        if cur:
            grouped.append((cur_lbl, cur))
        # перенесённые фразы: окно в turns, где метка источника заменяется
        # итоговой — иначе expand_segments при рендере разрежет строку
        # по старой диаграмме и вывод рассогласуется с resort. Источник —
        # доминантный turn над фразой (для пословных кусков он может
        # отличаться от базы строки)
        for i, (p, lbl) in enumerate(zip(parts, labels)):
            if not emb_cache.get(i):
                continue
            src = base
            if tl is not None:
                tl_lbl, _r = tl.dominant(float(p["s"]), float(p["e"]))
                if tl_lbl:
                    src = tl_lbl
            if lbl != src:
                turn_edits.append((float(p["s"]), float(p["e"]), lbl, src))
        for lbl, grp in grouped:
            if lbl not in centroids:
                vecs = [emb_cache[i] for i, _p in grp if emb_cache.get(i)]
                cen = centroid_from_embeddings(vecs)
                if cen:
                    centroids[lbl] = cen
        # сегмент сохраняет первую группировку (начало строки), остальные
        # идут новыми сегментами; при смене голоса в начале и сегмент меняет
        # кластер на первой группы
        was_multi = seg.speaker_source == "multi_voice"
        anchor_lbl, anchor_grp = grouped[0]
        rest = grouped[1:]
        if anchor_lbl != base:
            name, source, hint = name_for(anchor_lbl)
            anchor_dur = sum(float(p["e"]) - float(p["s"])
                             for _i, p in anchor_grp)
            seg.speaker_id = anchor_lbl
            seg.diar_label = anchor_lbl
            seg.speaker_name = name
            seg.speaker_source = source
            seg.needs_review = needs_review_for(anchor_lbl, anchor_dur, source,
                                                hint)
            ensure_review(anchor_lbl, anchor_dur)
        elif was_multi and tl is not None:
            # строка была смешанной, но после разбивки якорь стал одноголосым:
            # снимаем flag смешения, если покрытие больше не mixed
            a0 = float(anchor_grp[0][1]["s"])
            a1 = float(anchor_grp[-1][1]["e"])
            _albl, aratio = tl.dominant(a0, a1)
            if aratio >= overlap_ratio_min():
                seg.speaker_source = ("voiceprint" if seg.speaker_name
                                      else "unresolved")
                seg.needs_review = not bool(seg.speaker_name)
        seg.text = join_parts([p for _i, p in anchor_grp])
        seg.asr_json = [p for _i, p in anchor_grp]
        seg.t_start = float(anchor_grp[0][1]["s"])
        seg.t_end = float(anchor_grp[-1][1]["e"])
        for lbl, grp in rest:
            name, source, hint = name_for(lbl)
            grp_dur = sum(float(p["e"]) - float(p["s"]) for _i, p in grp)
            s.add(Segment(job_id=job_id, speaker_id=lbl, diar_label=lbl,
                          speaker_name=name, speaker_source=source,
                          needs_review=needs_review_for(lbl, grp_dur, source,
                                                        hint),
                          t_start=float(grp[0][1]["s"]),
                          t_end=float(grp[-1][1]["e"]),
                          text=join_parts([p for _i, p in grp]),
                          lang=seg.lang, engine=seg.engine,
                          confidence=seg.confidence,
                          asr_json=[p for _i, p in grp]))
            created += 1
            ensure_review(lbl, grp_dur)
    if turn_edits:
        # turns — собственность job (шкалы всей записи): печатаем переносы,
        # чтобы стенограмма/протокол (expand_segments) резались по уточнённой
        # диаграмме, а не по исходной
        job = s.get(Job, job_id)
        if job is not None and job.diar_turns:
            job.diar_turns = apply_turn_edits(job.diar_turns, turn_edits)
    return created
