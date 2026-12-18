"""Уточнения говорящих (/api/reviews*): ответы и операции над фрагментами."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select

from ..core.db import get_session
from ..core.models import ReviewRequest, Segment, SessionEvent, VoiceProfile
from ..core.validation import ANSWERED_BY_MAX, clip_str
from .common import actor_name as _actor_name
from .common import log

router = APIRouter()

@router.get("/api/reviews")
def api_reviews(status: str = "pending"):
    with get_session() as s:
        rows = s.scalars(select(ReviewRequest).where(
            ReviewRequest.status == status)).all()
        out = []
        for r in rows:
            cand = s.get(VoiceProfile, r.candidate_profile_id) if r.candidate_profile_id else None
            out.append({"id": r.id, "job_id": r.job_id, "cluster_label": r.cluster_label,
                        "candidate": cand.employee_name if cand else None,
                        "candidate_id": r.candidate_profile_id,
                        "similarity": r.similarity, "status": r.status})
        return out


class ReviewAnswer(BaseModel):
    employee_id: int | None = None
    employee_name: str | None = None
    create_new: bool = False


@router.post("/api/reviews/{rid}")
def api_answer_review(rid: int, body: ReviewAnswer, request: Request):
    """FT-28: ответ оператора; применяется ко всему кластеру."""
    from ..core.speaker import apply_review_answer
    with get_session() as s:
        r = s.get(ReviewRequest, rid)
        if r is None:
            raise HTTPException(404)
        job_id = r.job_id
        cluster = r.cluster_label
    try:
        # answered_by уходит в String(64): clip иначе длинное значение даёт
        # DataError/500 (аудит 12.2026). Имя берётся из сессии/ключа, НЕ из
        # тела запроса: оператор не может приписать ответ чужому
        name = apply_review_answer(
            rid, body.employee_id, body.employee_name, body.create_new,
            clip_str(_actor_name(request), ANSWERED_BY_MAX,
                     field="review.answered_by"))
    except ValueError as e:
        # Пустое ФИО (P3-9): 400, а не 500 и не безымянный профиль.
        raise HTTPException(400, str(e)) from e
    _enqueue_voice_enroll(job_id, cluster)
    from ..core.pipeline import resume_after_reviews
    done_now = resume_after_reviews(job_id)
    return {"ok": True, "name": name, "job_done": done_now}


def _enqueue_voice_enroll(job_id: int, cluster_label: str) -> None:
    """Реестр голоса: уточнение оператора улучшает эталон — пересчитать
    embedding профиля в worker (там pyannote). В direct mode (тесты/без
    redis) — noop: в api живых embedding не бывает."""
    from ..core.queue import enqueue_job
    try:
        enqueue_job("speaker", "mnema.worker.tasks.run_voice_enroll",
                    job_id, cluster_label)
    except Exception as e:  # noqa: BLE001 — enroll не ронит ответ оператора
        log.warning("voice enroll enqueue failed (job %s, %s): %s",
                    job_id, cluster_label, e)

@router.delete("/api/reviews/{rid}/segments/{seg_id}")
def api_exclude_review_segment(rid: int, seg_id: int, request: Request):
    """Удалить фрагмент из кластера: сегмент переносится в собственный
    подкластер и получает штучную pending review-request."""
    from ..core.pipeline import resume_after_reviews
    with get_session() as s:
        r = s.get(ReviewRequest, rid)
        seg = s.get(Segment, seg_id)
        if r is None or seg is None or seg.job_id != r.job_id or seg.speaker_id != r.cluster_label:
            raise HTTPException(404)
        if r.status != "pending":
            raise HTTPException(409, "уточнение уже отвечено")
        new_label = f"{r.cluster_label}-x{seg.id}"
        seg.speaker_id = new_label
        seg.speaker_name = None
        seg.speaker_source = "unresolved"
        seg.needs_review = True
        s.add(SessionEvent(job_id=r.job_id, event="segment_detached",
                           detail=f"фрагмент {seg.id} -> {new_label}"))
        left = s.scalars(select(Segment).where(
            Segment.job_id == r.job_id,
            Segment.speaker_id == r.cluster_label,
            Segment.excluded.is_(False))).first()
        review_closed = False
        if left is None:
            r.status = "superseded"
            r.answered_by = _actor_name(request)
            r.answered_ts = dt.datetime.now(dt.timezone.utc)
            review_closed = True
        dup = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == r.job_id,
            ReviewRequest.cluster_label == new_label,
            ReviewRequest.status == "pending")).first()
        if dup is None:
            s.add(ReviewRequest(job_id=r.job_id, cluster_label=new_label))
        job_id = r.job_id
        s.commit()
    done_now = resume_after_reviews(job_id) if review_closed else False
    return {"ok": True, "cluster_label": new_label, "review_closed": review_closed,
            "job_done": done_now}


@router.post("/api/reviews/{rid}/segments/{seg_id}/exclude")
def api_exclude_segment_from_analysis(rid: int, seg_id: int, request: Request):
    """Исключить фрагмент из анализа полностью (два голоса/посторонние
    звуки): сегмент отмечается excluded и не попадает в стено/протокол.
    Если в кластере не осталось неисключённых фрагментов — review-request
    закрывается и анализ возобновляется."""
    from ..core.pipeline import resume_after_reviews
    with get_session() as s:
        r = s.get(ReviewRequest, rid)
        seg = s.get(Segment, seg_id)
        if r is None or seg is None or seg.job_id != r.job_id or seg.speaker_id != r.cluster_label:
            raise HTTPException(404)
        if r.status != "pending":
            raise HTTPException(409, "уточнение уже отвечено")
        seg.excluded = True
        seg.needs_review = False
        seg.speaker_source = "excluded"
        s.add(SessionEvent(job_id=r.job_id, event="segment_excluded",
                           detail=f"фрагмент {seg.id} (кластер {r.cluster_label})"))
        remaining = s.scalars(select(Segment).where(
            Segment.job_id == r.job_id,
            Segment.speaker_id == r.cluster_label,
            Segment.excluded.is_(False))).first()
        cluster_closed = remaining is None
        if cluster_closed:
            r.status = "excluded"
            r.answered_by = _actor_name(request)
            r.answered_ts = dt.datetime.now(dt.timezone.utc)
        job_id = r.job_id
        s.commit()
    done_now = resume_after_reviews(job_id) if cluster_closed else False
    return {"ok": True, "cluster_closed": cluster_closed, "job_done": done_now}


@router.post("/api/reviews/{rid}/segments/{seg_id}/mix")
def api_mark_segment_voice_mix(rid: int, seg_id: int, request: Request):
    """Пометить фрагмент как микс двух голосов (перебивают друг друга):
    сегмент не распознаётся как отдельный голос (в embedding и имена не идёт),
    но остаётся в стено/протоколе с пометкой «два голоса». Если в кластере
    не осталось фрагментов, ждущих решения, — review закрывается
    (status=mixed) и анализ возобновляется."""
    from ..core.pipeline import resume_after_reviews
    with get_session() as s:
        r = s.get(ReviewRequest, rid)
        seg = s.get(Segment, seg_id)
        if r is None or seg is None or seg.job_id != r.job_id or seg.speaker_id != r.cluster_label:
            raise HTTPException(404)
        if r.status != "pending":
            raise HTTPException(409, "уточнение уже отвечено")
        if seg.excluded:
            raise HTTPException(409, "фрагмент уже исключён")
        seg.speaker_source = "voice_mix"
        seg.speaker_name = None  # hint-имя до mix: под него нельзя писать двух людей
        seg.needs_review = False
        s.add(SessionEvent(job_id=r.job_id, event="segment_mixed",
                           detail=f"фрагмент {seg.id} (кластер {r.cluster_label})"))
        # closure-критерий отличается от exclude: здесь закрываем, когда не осталось
        # фрагментов, ЖДУЩИХ решения (needs_review), а не когда кластер опустел, —
        # именные фрагменты кластера остаются в нём и в стенограмме
        waiting = s.scalars(select(Segment).where(
            Segment.job_id == r.job_id,
            Segment.speaker_id == r.cluster_label,
            Segment.excluded.is_(False),
            Segment.needs_review.is_(True))).first()
        cluster_closed = waiting is None
        if cluster_closed:
            r.status = "mixed"
            r.answered_by = _actor_name(request)
            r.answered_ts = dt.datetime.now(dt.timezone.utc)
        job_id = r.job_id
        s.commit()
    done_now = resume_after_reviews(job_id) if cluster_closed else False
    return {"ok": True, "cluster_closed": cluster_closed, "job_done": done_now}


@router.post("/api/reviews/{rid}/segments/{seg_id}/skip")
def api_skip_segment_speaker(rid: int, seg_id: int, request: Request):
    """Пропустить говорящего фрагмента: реплика остаётся в стено/протоколе
    без имени («Нет говорящего»), голос не распознаётся и в embedding не идёт.
    Если в кластере не осталось фрагментов, ждущих решения, — review
    закрывается (status=skipped) и анализ возобновляется."""
    from ..core.pipeline import resume_after_reviews
    with get_session() as s:
        r = s.get(ReviewRequest, rid)
        seg = s.get(Segment, seg_id)
        if r is None or seg is None or seg.job_id != r.job_id or seg.speaker_id != r.cluster_label:
            raise HTTPException(404)
        if r.status != "pending":
            raise HTTPException(409, "уточнение уже отвечено")
        if seg.excluded:
            raise HTTPException(409, "фрагмент уже исключён")
        seg.speaker_source = "voice_skip"
        seg.speaker_name = None
        seg.needs_review = False
        s.add(SessionEvent(job_id=r.job_id, event="segment_skipped",
                           detail=f"фрагмент {seg.id} (кластер {r.cluster_label})"))
        # closure-критерий как у mix: закрываем, когда не осталось ЖДУЩИХ
        # решения фрагментов — именные фрагменты кластера остаются в нём
        waiting = s.scalars(select(Segment).where(
            Segment.job_id == r.job_id,
            Segment.speaker_id == r.cluster_label,
            Segment.excluded.is_(False),
            Segment.needs_review.is_(True))).first()
        cluster_closed = waiting is None
        if cluster_closed:
            r.status = "skipped"
            r.answered_by = _actor_name(request)
            r.answered_ts = dt.datetime.now(dt.timezone.utc)
        job_id = r.job_id
        s.commit()
    done_now = resume_after_reviews(job_id) if cluster_closed else False
    return {"ok": True, "cluster_closed": cluster_closed, "job_done": done_now}
