"""Диагностика распознавания голосов (P0.3): профили, сегменты, уточнения,
диаризация. Используется API/страницей «Реестр голосов» и CLI:
    python -m mnema.core.voice_diagnostics [--json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from collections import Counter

from sqlalchemy import func, select

from .db import get_session
from .models import Job, ReviewRequest, Segment, SessionEvent, VoiceProfile
from .speaker import (embedding_model, profile_embedding_model,
                      profile_embedding_vectors, profile_needs_reembed)
from .voice_calibration import calibrate_from_db


def _vector_dims(v) -> list[int]:
    out = []
    for vec in [v.embedding] + list(v.ref_embeddings or []):
        if vec:
            out.append(len(vec))
    return out


def profile_summary(s, v) -> dict:
    """Карточка профиля для диагностики/UI.

    repair_sources — число ЖИВЫХ источников пересборки эталона (0 при
    needs_reembed = голос придётся перерегистрировать: авто-repair его не
    чинит, записи съедены retention)."""
    from .speaker_backfill import profile_repair_source_keys
    vecs = profile_embedding_vectors(v)
    return {
        "id": v.id,
        "employee_name": v.employee_name,
        "embedding_model": profile_embedding_model(v),
        "dims": _vector_dims(v),
        "refs": len(v.ref_embeddings or []),
        "compatible_vectors": len(vecs),
        "needs_reembed": profile_needs_reembed(v),
        "repair_sources": len(profile_repair_source_keys(s, v)),
        "match_stats": v.match_stats or {},
    }


def collect_diagnostics(profiles: list | None = None,
                       include_calibration: bool = False) -> dict:
    """Сводка распознавания голосов. Калибровка (попарные cosine всех
    эталонов, O(n²)) — только по явному запросу: она тяжёлая и в страницах
    не нужна на каждой загрузке. profiles — уже загруженные строки
    (страница /voices грузит их сама — не читаем таблицу дважды); без них —
    выборка из БД здесь."""
    with get_session() as s:
        if profiles is None:
            profiles = list(s.scalars(select(VoiceProfile)).all())
        p_summaries = [profile_summary(s, v) for v in profiles]

        seg_rows = s.execute(select(
            Segment.speaker_source, func.count(Segment.id),
            func.coalesce(func.sum(Segment.t_end - Segment.t_start), 0.0)
        ).group_by(Segment.speaker_source)).all()
        by_source = {str(src or "unresolved"): {
            "segments": int(n), "duration_s": round(float(dur or 0.0), 1)}
            for src, n, dur in seg_rows}
        seg_total = sum(x["segments"] for x in by_source.values())
        seg_dur = sum(x["duration_s"] for x in by_source.values())

        rev_rows = s.execute(select(ReviewRequest.status, func.count(ReviewRequest.id))
                             .group_by(ReviewRequest.status)).all()
        reviews = {str(st): int(n) for st, n in rev_rows}

        diar_failed = s.scalar(select(func.count(func.distinct(SessionEvent.job_id))).where(
            SessionEvent.event == "diar_failed")) or 0
        jobs_with_turns = s.scalar(select(func.count(Job.id)).where(
            Job.diar_turns.is_not(None))) or 0
        jobs_total = s.scalar(select(func.count(Job.id))) or 0

    dims = Counter()
    models = Counter()
    for p in p_summaries:
        for d in p["dims"]:
            dims[d] += 1
        models[p["embedding_model"] or "legacy/unknown"] += 1

    out = {
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
        "current_embedding_model": embedding_model(),
        "profiles": {
            "total": len(p_summaries),
            "compatible": sum(1 for p in p_summaries if p["compatible_vectors"]),
            "needs_reembed": sum(1 for p in p_summaries if p["needs_reembed"]),
            "repairable": sum(1 for p in p_summaries
                              if p["needs_reembed"] and p["repair_sources"]),
            "unrepairable": sum(1 for p in p_summaries
                                if p["needs_reembed"] and not p["repair_sources"]),
            "empty": sum(1 for p in p_summaries if not p["dims"]),
            "dims": {str(k): v for k, v in sorted(dims.items())},
            "models": dict(models),
            "items": p_summaries,
        },
        "segments": {
            "total": seg_total,
            "duration_s": round(seg_dur, 1),
            "by_source": by_source,
            "unresolved_pct": round(
                100.0 * by_source.get("unresolved", {}).get("segments", 0) / seg_total, 1
            ) if seg_total else 0.0,
        },
        "reviews": {
            "by_status": reviews,
            "pending": reviews.get("pending", 0),
            "timeout": reviews.get("timeout", 0),
        },
        "diarization": {
            "jobs_total": int(jobs_total),
            "jobs_with_turns": int(jobs_with_turns),
            "diar_failed_jobs": int(diar_failed),
        },
    }
    if include_calibration:
        total_vecs = sum(p["compatible_vectors"] for p in p_summaries)
        if len(p_summaries) >= 2 and total_vecs <= 400:
            try:
                out["calibration"] = calibrate_from_db()
            except Exception as e:  # noqa: BLE001 — диагностика не должна падать
                out["calibration"] = {"error": str(e)}
        else:
            out["calibration"] = {"skipped": "нужно >=2 профилей и <=400 эталонов"}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Voice recognition diagnostics")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = collect_diagnostics(include_calibration=True)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    p, sg, rv, dr = res["profiles"], res["segments"], res["reviews"], res["diarization"]
    print(f"модель: {res['current_embedding_model']}")
    print(f"профили: {p['total']} (совместимых {p['compatible']}, "
          f"лечить {p['needs_reembed']}, пустых {p['empty']}); "
          f"размерности {p['dims']}")
    print(f"сегменты: {sg['total']}, unresolved {sg['unresolved_pct']}%: {sg['by_source']}")
    print(f"уточнения: {rv['by_status']}")
    print(f"диаризация: turns у {dr['jobs_with_turns']}/{dr['jobs_total']} встреч, "
          f"diar_failed {dr['diar_failed_jobs']}")
    cal = res.get("calibration") or {}
    if "eer" in cal:
        print(f"калибровка: EER {cal.get('eer')} при {cal.get('eer_threshold')}; "
              f"SPEAKER_T_CONFIRM~{cal.get('t_confirm')}, "
              f"SPEAKER_T_HINT~{cal.get('t_hint')} "
              f"(пар {cal.get('same_pairs')}/{cal.get('diff_pairs')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
