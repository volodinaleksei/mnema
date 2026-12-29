"""Регресс-тесты исправлений аудита голосового контура.

1. tiny-кластер: hint не повышается до auto (run_speaker — см. test_voice_quality).
2. phrase_resort: hint-имя перенесённой фразы остаётся на уточнении.
3. complete-linkage слияние кластеров (цепочка A~B~C не склеивается).
4. калибровка берёт ref-эталоны без среднего вектора.
5. OVERLAP_MIN_COVERAGE — единая настройка для эмбеддингов и mix-флага.
6. ответ оператора с несуществующим employee_id -> ValueError (400 в API).
"""
import os

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-audit")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-audit")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-audit.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

from pathlib import Path

import pytest
from sqlalchemy import create_engine, select


@pytest.fixture()
def db(monkeypatch, tmp_path):
    import mnema.core.models  # noqa: F401 — регистрация таблиц
    engine = create_engine(f"sqlite:///{tmp_path}/audit.db",
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    yield engine


# ---- 2. phrase_resort: hint-имя не гасит уточнение -------------------------

def _script_embeddings(monkeypatch, table):
    def fake_extract(src, t0, t1, dst):
        Path(dst).write_text(f"{t0:.3f};{t1:.3f}", encoding="utf-8")

    def fake_compute(path):
        t0s, t1s = Path(path).read_text(encoding="utf-8").split(";")
        return table.get((round(float(t0s), 3), round(float(t1s), 3)))

    monkeypatch.setattr("mnema.core.vad.extract_wav_slice", fake_extract)
    monkeypatch.setattr("mnema.core.speaker.compute_embedding_for_file",
                        fake_compute)


def _resort_hint_scenario(db, monkeypatch, verdict):
    """База SPEAKER_00 [1,0]; вторая фраза [0,1] уходит в SPEAKER_01 (центроид
    совпадает) — новая строка получает имя из match_cluster с заданным вердиктом.
    Длительность строки 6 c (>= SPEAKER_MIN_REVIEW_S), чтобы tiny-skip не
    вмешивался."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment, VoiceProfile
    from mnema.worker.tasks import _phrase_resort
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 10.0): [0.0, 1.0]})

    class P:
        id = 7
        employee_name = "Иван"

    monkeypatch.setattr("mnema.core.speaker.match_cluster",
                        lambda emb: (verdict, P(), 0.9))
    with get_session() as s:
        s.add(VoiceProfile(id=7, employee_name="Иван"))
        s.add(Job(id=77, topic="t", status="processing", source="upload"))
        s.add(Segment(job_id=77, t_start=0.0, t_end=10.0,
                      speaker_id="SPEAKER_00", diar_label="SPEAKER_00",
                      text="a b", asr_json=[{"s": 1.0, "e": 3.0, "t": "a"},
                                           {"s": 4.0, "e": 10.0, "t": "b"}]))
        s.commit()
    with get_session() as s:
        segs = list(s.scalars(select(Segment).where(
            Segment.job_id == 77).order_by(Segment.t_start)).all())
        _phrase_resort(s, 77, Path("/unused.wav"), segs,
                       {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]},
                       set())
        s.commit()
    with get_session() as s:
        return list(s.scalars(select(Segment).where(
            Segment.job_id == 77).order_by(Segment.id)).all())


def test_resort_hint_name_keeps_review_flag(db, monkeypatch):
    """hint-кандидат на перенесённой фразе остаётся на уточнении."""
    segs = _resort_hint_scenario(db, monkeypatch, "hint")
    moved = [s for s in segs if s.speaker_id == "SPEAKER_01"]
    assert len(moved) == 1
    assert moved[0].speaker_name == "Иван"
    assert moved[0].needs_review is True


def test_resort_auto_name_clears_review_flag(db, monkeypatch):
    """auto-имя на перенесённой фразе уточнения не требует (прежнее поведение)."""
    segs = _resort_hint_scenario(db, monkeypatch, "auto")
    moved = [s for s in segs if s.speaker_id == "SPEAKER_01"]
    assert len(moved) == 1
    assert moved[0].speaker_name == "Иван"
    assert moved[0].needs_review is False


# ---- 3. complete-linkage слияние -------------------------------------------

def _sim_table(pairs):
    def sim(a, b):
        if a == b:
            return 1.0
        return pairs.get((a, b), pairs.get((b, a), 0.0))
    return sim


def test_complete_linkage_does_not_chain_through_middle():
    """A~B и B~C выше порога, но A~C ниже — в одну группу не сливаем."""
    from mnema.core.speaker_match import complete_linkage_groups
    sim = _sim_table({("A", "B"): 0.9, ("B", "C"): 0.9, ("A", "C"): 0.1})
    groups = complete_linkage_groups(["A", "B", "C"], sim, 0.75)
    assert sorted(sorted(g) for g in groups.values()) == [["A", "B"], ["C"]]


def test_complete_linkage_merges_full_clique():
    from mnema.core.speaker_match import complete_linkage_groups
    sim = _sim_table({("A", "B"): 0.9, ("B", "C"): 0.85, ("A", "C"): 0.8})
    groups = complete_linkage_groups(["A", "B", "C"], sim, 0.75)
    assert len(groups) == 1
    assert sorted(list(groups.values())[0]) == ["A", "B", "C"]


def test_complete_linkage_below_threshold_keeps_singletons():
    from mnema.core.speaker_match import complete_linkage_groups
    sim = _sim_table({("A", "B"): 0.5})
    groups = complete_linkage_groups(["A", "B"], sim, 0.75)
    assert len(groups) == 2


def test_complete_linkage_empty_input():
    from mnema.core.speaker_match import complete_linkage_groups
    assert complete_linkage_groups([], lambda a, b: 1.0, 0.5) == {}


# ---- 4. калибровка: только ref-эталоны -------------------------------------

class _Prof:
    def __init__(self, embedding=None, refs=None, stats=None):
        self.embedding = embedding
        self.ref_embeddings = refs
        self.match_stats = stats or {}


def _e(i):
    """256-D one-hot: размерность текущей модели эмбеддингов."""
    v = [0.0] * 256
    v[i] = 1.0
    return v


def test_reference_vectors_exclude_mean_when_refs_present():
    from mnema.core.speaker import profile_reference_vectors
    v = _Prof(embedding=_e(2), refs=[_e(0), _e(1)])
    assert profile_reference_vectors(v) == [_e(0), _e(1)]


def test_reference_vectors_fallback_to_single_embedding():
    from mnema.core.speaker import profile_reference_vectors
    v = _Prof(embedding=[1.0, 0.0] + [0.0] * 254)
    assert len(profile_reference_vectors(v)) == 1


def test_reference_vectors_drop_wrong_dimension_and_model():
    from mnema.core.speaker import profile_reference_vectors
    v = _Prof(refs=[_e(0), [0.5] * 512])  # 512-D легаси отбрасывается
    assert profile_reference_vectors(v) == [_e(0)]
    foreign = _Prof(refs=[_e(0)],
                    stats={"embedding_model": "other/model"})
    assert profile_reference_vectors(foreign) == []


def test_collect_profile_groups_uses_refs_only(db):
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    from mnema.core.voice_calibration import collect_profile_groups
    with get_session() as s:
        s.add(VoiceProfile(id=1, employee_name="A", embedding=[0.6] * 256,
                           ref_embeddings=[[1.0] + [0.0] * 255]))
        s.commit()
    groups = collect_profile_groups()
    assert groups[1] == [[1.0] + [0.0] * 255]


# ---- 5. единая настройка перекрытия ----------------------------------------

def test_overlap_ratio_min_default(monkeypatch):
    monkeypatch.delenv("OVERLAP_MIN_COVERAGE", raising=False)
    from mnema.core.embedding import overlap_ratio_min
    assert overlap_ratio_min() == pytest.approx(0.7)


def test_overlap_ratio_min_reads_setting(monkeypatch):
    monkeypatch.setenv("OVERLAP_MIN_COVERAGE", "0.5")
    from mnema.core.embedding import overlap_ratio_min
    from mnema.core.speaker_match import overlap_ratio_min as sm_ratio
    assert overlap_ratio_min() == pytest.approx(0.5)
    assert sm_ratio() == pytest.approx(0.5)


def test_cluster_embedding_respects_overlap_setting(monkeypatch, tmp_path):
    """Фрагмент с покрытием 0.6 исключается при OVERLAP_MIN_COVERAGE=0.7 и
    берётся при 0.5 — порог действительно из настройки, а не константа."""
    from mnema.core import embedding as emb_mod

    class Seg:
        speaker_source = None
        t_start = 0.0
        t_end = 5.0

    calls = []
    monkeypatch.setattr(emb_mod, "compute_embedding_for_file",
                        lambda p: calls.append(1) or [1.0, 0.0])
    monkeypatch.setattr(emb_mod, "extract_wav_slice",
                        lambda *a, **k: None)
    monkeypatch.setattr(emb_mod, "label_at_turns",
                        lambda turns, t0, t1: ("A", 0.6))
    monkeypatch.setattr(emb_mod, "turn_subrange",
                        lambda turns, t0, t1, label: (t0, t1))
    turns = [[0.0, 5.0, "A"]]
    monkeypatch.setenv("OVERLAP_MIN_COVERAGE", "0.7")
    assert emb_mod.cluster_embedding(Path(tmp_path / "x.wav"), [Seg()],
                                     turns=turns) is None
    monkeypatch.setenv("OVERLAP_MIN_COVERAGE", "0.5")
    assert emb_mod.cluster_embedding(Path(tmp_path / "x.wav"), [Seg()],
                                     turns=turns) == [1.0, 0.0]


# ---- 6. несуществующий employee_id -----------------------------------------

def test_answer_with_missing_profile_raises_value_error(db):
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest
    from mnema.core.speaker import apply_review_answer
    with get_session() as s:
        s.add(Job(id=61, topic="t", status="awaiting_review", source="upload"))
        s.add(ReviewRequest(job_id=61, cluster_label="S0", status="pending"))
        s.commit()
        rid = s.scalars(select(ReviewRequest.id)).first()
    with pytest.raises(ValueError):
        apply_review_answer(rid, 999, None, False, "op")
    with get_session() as s:
        rv = s.get(ReviewRequest, rid)
        assert rv.status == "pending"  # до записи ничего не менялось
