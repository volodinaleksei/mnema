"""Калибровка порогов voiceprint по эталонам профилей (P0.2/P2.11).

Считает cosine-распределения «один человек» (пары эталонов внутри профиля)
и «разные люди» (пары между профилями) и предлагает пороги confirm/hint
под целевую долю ложных срабатываний. Офлайн, без pyannote — только
сохранённые векторы. Запуск:
    python -m mnema.core.voice_calibration [--target-far 0.01] [--json]
"""
from __future__ import annotations

import argparse
import itertools
import json
from statistics import median

from sqlalchemy import select

from .db import get_session
from .models import VoiceProfile
from .speaker import cosine, profile_reference_vectors


def collect_pair_scores(groups: dict[int, list[list[float]]]
                        ) -> tuple[list[float], list[float]]:
    """(same_scores, diff_scores) из векторов эталонов по группам-профилям."""
    same: list[float] = []
    diff: list[float] = []
    ids = sorted(groups)
    for pid in ids:
        vs = [v for v in groups[pid] if v]
        for a, b in itertools.combinations(vs, 2):
            same.append(cosine(a, b))
    for i, pa in enumerate(ids):
        for pb in ids[i + 1:]:
            for a in groups[pa]:
                for b in groups[pb]:
                    if a and b:
                        diff.append(cosine(a, b))
    return same, diff


def _rates(same: list[float], diff: list[float], t: float) -> tuple[float, float]:
    """(FAR, FRR): ложное принятие чужого и пропуск своего при пороге t."""
    far = (sum(1 for x in diff if x >= t) / len(diff)) if diff else 0.0
    frr = (sum(1 for x in same if x < t) / len(same)) if same else 0.0
    return far, frr


def eer_threshold(same: list[float], diff: list[float]) -> tuple[float | None, float | None]:
    """(порог EER, EER) по наблюдаемым score; None при нехватке данных."""
    if not same or not diff:
        return None, None
    candidates = sorted({0.0, 1.0} | set(same) | set(diff))
    best_t, best_gap, best_eer = None, 2.0, None
    for t in candidates:
        far, frr = _rates(same, diff, t)
        gap = abs(far - frr)
        if gap < best_gap:
            best_t, best_gap, best_eer = t, gap, (far + frr) / 2.0
    return best_t, best_eer


def threshold_for_far(same: list[float], diff: list[float],
                      target_far: float = 0.01) -> float | None:
    """Минимальный порог, при котором FAR <= target_far (и максимум FRR)."""
    if not same or not diff:
        return None
    candidates = sorted(set(same) | set(diff))
    for t in candidates:
        far, _frr = _rates(same, diff, t)
        if far <= target_far:
            return t
    return 1.0


def threshold_for_recall(same: list[float], diff: list[float],
                         target_recall: float = 0.9) -> float | None:
    """Максимальный порог, при котором доля своих >= target_recall."""
    if not same or not diff:
        return None
    candidates = sorted(set(same) | set(diff), reverse=True)
    for t in candidates:
        far, frr = _rates(same, diff, t)
        if (1.0 - frr) >= target_recall:
            return t
    return 0.0


def _q(values: list[float], q: float) -> float | None:
    if not values:
        return None
    xs = sorted(values)
    idx = min(len(xs) - 1, max(0, int(round((len(xs) - 1) * q))))
    return xs[idx]


def suggest_thresholds(same: list[float], diff: list[float],
                       target_far: float = 0.01) -> dict:
    """Сводка и предложенные confirm/hint пороги (None, если пар мало)."""
    t_eer, eer = eer_threshold(same, diff)
    t_conf = threshold_for_far(same, diff, target_far)
    t_hint = threshold_for_recall(same, diff, 0.9)
    if t_conf is not None and t_hint is not None and t_hint > t_conf:
        t_hint = t_conf
    def r(v):
        return None if v is None else round(float(v), 4)
    return {
        "same_pairs": len(same),
        "diff_pairs": len(diff),
        "same_median": r(median(same)) if same else None,
        "diff_median": r(median(diff)) if diff else None,
        "same_p10": r(_q(same, 0.1)),
        "diff_p90": r(_q(diff, 0.9)),
        "eer_threshold": r(t_eer),
        "eer": r(eer),
        "t_confirm": r(t_conf),
        "t_hint": r(t_hint),
        "target_far": target_far,
    }


def collect_profile_groups() -> dict[int, list[list[float]]]:
    """Совместимые ref-эталоны по профилям из БД (без среднего вектора)."""
    groups: dict[int, list[list[float]]] = {}
    with get_session() as s:
        for v in s.scalars(select(VoiceProfile)).all():
            vecs = profile_reference_vectors(v)
            if vecs:
                groups[v.id] = vecs
    return groups


def calibrate_from_db(target_far: float = 0.01) -> dict:
    same, diff = collect_pair_scores(collect_profile_groups())
    return suggest_thresholds(same, diff, target_far=target_far)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Calibrate voiceprint thresholds")
    ap.add_argument("--target-far", type=float, default=0.01)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = calibrate_from_db(target_far=args.target_far)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"same pairs: {res['same_pairs']}, diff pairs: {res['diff_pairs']}")
        print(f"same median: {res['same_median']} (p10 {res['same_p10']})")
        print(f"diff median: {res['diff_median']} (p90 {res['diff_p90']})")
        print(f"EER: {res['eer']} at {res['eer_threshold']}")
        print(f"suggested SPEAKER_T_CONFIRM={res['t_confirm']} "
              f"SPEAKER_T_HINT={res['t_hint']} "
              f"(target FAR {res['target_far']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
