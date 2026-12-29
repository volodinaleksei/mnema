"""Embedding кластера говорящих (аудит 12.2026).

Раньше `core/speaker.py` и `core/speaker_backfill.py` импортировали
приватный `_cluster_embedding` из worker.tasks — core зависел от worker
(слой был вывернут). Здесь — общая логика в core; worker.tasks оставляет
тонкие алиасы для обратной совместимости вызовов.
"""
from __future__ import annotations

import math
import tempfile
from pathlib import Path

from . import settings
from .diarize import label_at_turns
from .speaker import compute_embedding_for_file
from .vad import extract_wav_slice

EMBED_MAX_SEGS = 10        # лучших фрагментов на кластер (качество > скорость)


def embed_min_s() -> float:
    """EMBED_MIN_S: минимальная длительность фрагмента для embedding (s).

    Дефолт снижен 1.5 -> 0.8 (12.2026): короткие реплики-вставки («да», «ну»)
    образуют собственные кластеры диаризации; при пороге 1.5 с весь их материал
    отфильтровывался, эмбеддинга не было вовсе и кластер было невозможно
    опознать никогда. Взвешивание по длительности (cluster_embedding) гасит
    возросший шум от мелких фрагментов."""
    try:
        return float(settings.get("EMBED_MIN_S", "0.8") or 0.8)
    except ValueError:
        return 0.8


def overlap_ratio_min() -> float:
    """OVERLAP_MIN_COVERAGE: доля доминантного говорящего, ниже которой
    фрагмент считается смешанным (наложение) и в эмбеддинг не идёт."""
    try:
        return float(settings.get("OVERLAP_MIN_COVERAGE", "0.7") or 0.7)
    except ValueError:
        return 0.7


def turn_subrange(turns: list, t0: float, t1: float, label: str
                  ) -> tuple[float, float] | None:
    """Самый длинный подинтервал [t0, t1], покрытый turn `label`."""
    best: tuple[float, float] | None = None
    for ts, te, spk in turns:
        if spk != label:
            continue
        a, b = max(ts, t0), min(te, t1)
        if b - a <= 0:
            continue
        if best is None or (b - a) > (best[1] - best[0]):
            best = (a, b)
    return best


def cluster_embedding(wav: Path, segs: list, turns: list | None = None
                      ) -> list[float] | None:
    """Среднее по ЛУЧШИМ чистым фрагментам кластера.

    Раньше брались первые 5 сегментов >= 1.5 s — самые ранние, а не самые
    богатые; теперь отбор по длительности. Если есть turns диаризации,
    в embedding берётся только часть сегмента, покрытая turn кластера
    (чистый подинтервал >= EMBED_MIN_S); сегменты с наложением пропускаются."""
    cands: list[tuple[float, float, float]] = []  # (dur, t0, t1)
    overlap_min = overlap_ratio_min()
    for seg in segs:
        if seg.speaker_source in ("multi_voice", "voice_mix", "voice_skip"):
            continue
        t0, t1 = seg.t_start, seg.t_end
        if turns:
            label, ratio = label_at_turns(turns, t0, t1)
            if ratio >= overlap_min and label:
                clean = turn_subrange(turns, t0, t1, label)
                if clean is None:
                    continue
                t0, t1 = clean
            else:
                continue  # наложение / метка не ясна — в шумные эталоны не идёт
        if t1 - t0 >= embed_min_s():
            cands.append((t1 - t0, t0, t1))
    cands.sort(reverse=True)
    cands = cands[:EMBED_MAX_SEGS]
    if not cands:
        return None
    vecs: list[tuple[list[float], float]] = []
    for dur, t0, t1 in cands:
        with tempfile.NamedTemporaryFile(suffix=".wav") as tf:
            extract_wav_slice(wav, t0, t1, Path(tf.name))
            vec = compute_embedding_for_file(Path(tf.name))
        if vec:
            # длинные чистые фрагменты дают более устойчивый эмбеддинг:
            # вклад взвешен длительностью (короткие реплики не перетягивают
            # среднее наравне с десятисекундными)
            vecs.append((vec, max(0.1, float(dur or 0.0))))
    if not vecs:
        return None
    vec_list = [v for v, _w in vecs]
    weights = [w for _v, w in vecs]
    n = len(vec_list[0])
    total_w = sum(weights) or 1.0
    mean = [sum(v[i] * w for v, w in zip(vec_list, weights)) / total_w
            for i in range(n)]
    norm = math.sqrt(sum(x * x for x in mean)) or 1.0
    return [x / norm for x in mean]
