"""Фразовая voiceprint-перепроверка (_phrase_resort) + DIAR_SEG_STEP/EMBED_MIN_S.

Pyannote в этих тестах подменяется: extract_wav_slice пишет в файл ключ
[ t0, t1 ], компьютер эмбеддингов возвращает вектор по ключу — эмбеддинг
фразы определяет «заскриптованную» правду о том, кто говорил.
"""
import datetime as dt
import os

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-phrase")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-phrase")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-phrase.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

import pytest
from sqlalchemy import create_engine, select


@pytest.fixture()
def db(monkeypatch, tmp_path):
    # ФАЙЛОВАЯ (а не :memory:/StaticPool): match_cluster открывает вложенную
    # сессию — на одном общем соединении StaticPool он откатывает внешнюю
    # транзакцию; файловая БД здесь как в продукции.
    import mnema.core.models  # noqa: F401 — регистрация таблиц в metadata до create_all
    engine = create_engine(f"sqlite:///{tmp_path}/mnema-test.db",
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    yield engine


def _mk_job(job_id, segs_spec):
    """segs_spec: [(t_start, t_end, parts|None, label)] -> список id сегментов."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        s.add(Job(id=job_id, topic="t", status="processing", source="upload"))
        ids = []
        for t0, t1, parts, label in segs_spec:
            seg = Segment(job_id=job_id, t_start=t0, t_end=t1,
                          speaker_id=label, diar_label=label,
                          text=" ".join(p["t"] for p in (parts or [])),
                          asr_json=parts)
            s.add(seg)
            s.flush()
            ids.append(seg.id)
        s.commit()
        return ids


def _script_embeddings(monkeypatch, table):
    """table: {(s, e): vector|None} для фраз; ключ — именно таймстампы части."""
    from pathlib import Path

    def fake_extract(src, t0, t1, dst):
        Path(dst).write_text(f"{t0:.3f};{t1:.3f}", encoding="utf-8")

    def fake_compute(path):
        t0s, t1s = Path(path).read_text(encoding="utf-8").split(";")
        return table.get((round(float(t0s), 3), round(float(t1s), 3)))

    monkeypatch.setattr("mnema.core.vad.extract_wav_slice", fake_extract)
    monkeypatch.setattr("mnema.core.speaker.compute_embedding_for_file",
                        fake_compute)


def _resort(job_id, centroids, locked=()):
    from pathlib import Path
    from mnema.core.db import get_session
    from mnema.worker.tasks import _phrase_resort
    with get_session() as s:
        from mnema.core.models import Segment
        segs = list(s.scalars(select(Segment).where(
            Segment.job_id == job_id).order_by(Segment.t_start)).all())
        n = _phrase_resort(s, job_id, Path("/unused.wav"), segs,
                           dict(centroids), set(locked))
        s.commit()
        return n


def _all_segs(job_id):
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    with get_session() as s:
        return list(s.scalars(select(Segment).where(
            Segment.job_id == job_id).order_by(Segment.t_start)).all())


# ---- перенос фразы в синтетический подкластер -------------------------------

def test_intruder_phrase_moves_to_synthetic_cluster(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(100, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "moya fraza"},
                              {"s": 4.0, "e": 6.0, "t": "chuuzaya"}],
                 "SPEAKER_00")])
    n = _resort(100, {"SPEAKER_00": [1.0, 0.0]})
    assert n == 1
    segs = _all_segs(100)
    assert len(segs) == 2
    assert segs[0].text == "moya fraza"
    assert segs[0].speaker_id == "SPEAKER_00"
    assert segs[1].speaker_id == "SPEAKER_00-p%s" % segs[0].id
    assert segs[1].text == "chuuzaya"
    assert (segs[1].t_start, segs[1].t_end) == (4.0, 6.0)
    assert segs[1].needs_review is True
    assert segs[1].speaker_name is None


def test_synthetic_cluster_gets_pending_review(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(101, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    _resort(101, {"SPEAKER_00": [1.0, 0.0]})
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    with get_session() as s:
        new_label = s.scalars(select(Segment.speaker_id).where(
            Segment.job_id == 101,
            Segment.speaker_id.like("SPEAKER_00-p%"))).first()
        rv = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 101,
            ReviewRequest.cluster_label == new_label)).first()
        assert rv is not None and rv.status == "pending"


def test_short_intruder_still_gets_pending_review(db, monkeypatch):
    """Регресс P1-5: вставка второго голоса короче SPEAKER_MIN_REVIEW_S (4 c)
    не должна молча уходить в синтетический кластер — оператору нужен вопрос."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 5.0): [0.0, 1.0]})
    _mk_job(130, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "moya"},
                              {"s": 4.0, "e": 5.0, "t": "chuzhaya"}],
                  "SPEAKER_00")])
    assert _resort(130, {"SPEAKER_00": [1.0, 0.0]}) == 1
    segs = _all_segs(130)
    moved = [s for s in segs if s.text == "chuzhaya"][0]
    assert moved.speaker_id.startswith("SPEAKER_00-p")
    assert moved.speaker_name is None
    assert moved.needs_review is True
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    with get_session() as s:
        rv = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 130,
            ReviewRequest.cluster_label == moved.speaker_id)).first()
        assert rv is not None and rv.status == "pending"


def test_short_noise_fragment_of_same_cluster_no_review(db, monkeypatch):
    """Tiny-skip для своего же кластера сохранён: короткий обрывок той же
    метки не режется и не получает review (это не второй голос)."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 5.0): [1.0, 0.0]})
    _mk_job(131, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "moya"},
                              {"s": 4.0, "e": 5.0, "t": "shum"}],
                  "SPEAKER_00")])
    assert _resort(131, {"SPEAKER_00": [1.0, 0.0]}) == 0
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    with get_session() as s:
        rvs = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 131)).all()
        assert rvs == []
        assert all(not seg.needs_review for seg in _all_segs(131))


def test_is_synthetic_label():
    from mnema.core.speaker_match import is_synthetic_label
    assert is_synthetic_label("SPEAKER_00-p12") is True
    assert is_synthetic_label("A-p1") is True
    assert is_synthetic_label("SPEAKER_00") is False
    assert is_synthetic_label("SPEAKER_00-x12") is False
    assert is_synthetic_label(None) is False
    assert is_synthetic_label("") is False


# ---- перенос в известный кластер ---------------------------------------------

def test_phrase_matching_other_cluster_label(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(102, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    _resort(102, {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]})
    segs = _all_segs(102)
    assert len(segs) == 2
    assert segs[1].speaker_id == "SPEAKER_01"


def test_existing_other_cluster_review_not_duplicated(db, monkeypatch):
    """У известного кластера review из main-цикла есть — второй не создать.
    Ключи векторов таковы, что вторая фраза находит SPEAKER_01, а не
    синтетику."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(103,
            [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                         {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    _resort(103, {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]})
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    with get_session() as s:
        rvs = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 103,
            ReviewRequest.cluster_label == "SPEAKER_01")).all()
        assert len(rvs) == 0  # известные кластеры review не получают здесь


# ---- якорь (первая группа) меняет кластер сегмента ---------------------------

def test_anchor_change_relabels_segment(db, monkeypatch):
    """Фраза чужого голоса в НАЧАЛЕ строки: сам сегмент переходит в другой
    кластер, свои фразы идут отдельным сегментом."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(104, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "chuzhaya"},
                              {"s": 4.0, "e": 6.0, "t": "moya"}], "SPEAKER_00")])
    _resort(104, {"SPEAKER_00": [0.0, 1.0], "SPEAKER_01": [1.0, 0.0]})
    segs = _all_segs(104)
    assert len(segs) == 2
    assert segs[0].speaker_id == "SPEAKER_01"
    assert segs[0].text == "chuzhaya"
    assert segs[1].speaker_id == "SPEAKER_00"
    assert segs[1].text == "moya"


# ---- слияние групп и пропускаемые случаи -------------------------------------

def test_consecutive_same_label_parts_merge_into_one_piece(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 5.0): [1.0, 0.0],
                                     (6.0, 8.0): [0.0, 1.0],
                                     (9.0, 11.0): [0.0, 1.0]})
    _mk_job(105, [(0.0, 11.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                               {"s": 4.0, "e": 5.0, "t": "b"},
                               {"s": 6.0, "e": 8.0, "t": "c"},
                               {"s": 9.0, "e": 11.0, "t": "d"}],
                   "SPEAKER_00")])
    n = _resort(105, {"SPEAKER_00": [1.0, 0.0]})
    assert n == 1
    segs = _all_segs(105)
    assert [s.text for s in segs] == ["a b", "c d"]


def test_single_label_line_untouched(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.9, 0.1]})
    _mk_job(106, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    assert _resort(106, {"SPEAKER_00": [1.0, 0.0]}) == 0
    assert len(_all_segs(106)) == 1


def test_short_phrase_not_verified(db, monkeypatch):
    """Фраза короче PHRASE_VERIFY_MIN_S не проверяется и остаётся базе."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0]})
    _mk_job(107, [(0.0, 15.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                               {"s": 14.5, "e": 15.0, "t": "b"}],
                  "SPEAKER_00")])
    assert _resort(107, {"SPEAKER_00": [1.0, 0.0]}) == 0


def test_standalone_short_phrase_uses_diarization_label(db, monkeypatch):
    """Одиночная короткая фраза исправляется по уверенному diar turn."""
    _script_embeddings(monkeypatch, {})
    _mk_job(113, [(0.0, 0.5, [{"s": 0.0, "e": 0.5, "t": "да"}],
                              "SPEAKER_00")])
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        s.get(Job, 113).diar_turns = [[0.0, 0.5, "SPEAKER_01"]]
        s.commit()

    assert _resort(113, {"SPEAKER_00": [1.0, 0.0],
                         "SPEAKER_01": [0.0, 1.0]}) == 0
    seg = _all_segs(113)[0]
    assert seg.speaker_id == "SPEAKER_01"


def test_keep_threshold(db, monkeypatch):
    """Cos 0.5 с базой (>= PHRASE_KEEP_COS 0.3) — фраза остаётся, несмотря
    на более высокое сходство с чужим центроидом (нет отрыва по правилу)."""
    other = [0.0, 1.0]
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.6, 0.8]})
    _mk_job(108, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    assert _resort(108, {"SPEAKER_00": [1.0, 0.0],
                         "SPEAKER_01": other}) == 0


def test_locked_cluster_untouched(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(109, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    assert _resort(109, {"SPEAKER_00": [1.0, 0.0]}, locked={"SPEAKER_00"}) == 0
    assert len(_all_segs(109)) == 1


def test_kill_switch_disables(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    monkeypatch.setenv("PHRASE_VERIFY", "0")
    _mk_job(110, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    assert _resort(110, {"SPEAKER_00": [1.0, 0.0]}) == 0
    assert len(_all_segs(110)) == 1


def test_multi_voice_segment_resorted(db, monkeypatch):
    """multi_voice больше не пропускается (часть C): фразы строки
    проверяются по эмбеддингам и чужая уходит в подкластер."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    from mnema.core.db import get_session
    ids = _mk_job(111, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                                     {"s": 4.0, "e": 6.0, "t": "b"}],
                         "SPEAKER_00")])
    with get_session() as s:
        from mnema.core.models import Segment
        s.get(Segment, ids[0]).speaker_source = "multi_voice"
        s.commit()
    assert _resort(111, {"SPEAKER_00": [1.0, 0.0]}) == 1
    segs = _all_segs(111)
    assert len(segs) == 2
    assert segs[1].speaker_id.startswith("SPEAKER_00-p")


def test_names_from_resident_segments_propagate(db, monkeypatch):
    """Имя второго кластера, уже присвоенное (ответ оператора/voiceprint),
    передаётся уточнённой фразе."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(112, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00"),
                  (20.0, 25.0, None, "SPEAKER_01")])
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    with get_session() as s:
        for seg in s.scalars(select(Segment).where(
                Segment.job_id == 112)).all():
            if seg.speaker_id == "SPEAKER_01":
                seg.speaker_name = "Petrov P.P."
                seg.speaker_source = "voiceprint"
        s.commit()
    _resort(112, {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]})
    segs = _all_segs(112)
    moved = [s for s in segs if s.text == "b"][0]
    assert moved.speaker_name == "Petrov P.P."
    assert moved.needs_review is False


# ---- _supersede_empty_reviews -------------------------------------------------

def _add_review(job_id, cluster, status="pending"):
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    with get_session() as s:
        s.add(ReviewRequest(job_id=job_id, cluster_label=cluster,
                            status=status))
        s.commit()


def _reviews(job_id):
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    with get_session() as s:
        return {r.cluster_label: r.status for r in s.scalars(
            select(ReviewRequest).where(ReviewRequest.job_id == job_id))}


def test_supersede_closes_empty_synthetic_cluster(db):
    _mk_job(120, [(0.0, 5.0, None, "SPEAKER_00")])
    _add_review(120, "SPEAKER_00-x123")
    from mnema.core.db import get_session
    from mnema.worker.tasks import _supersede_empty_reviews
    with get_session() as s:
        assert _supersede_empty_reviews(s, 120) == 1
        s.commit()
    assert _reviews(120)["SPEAKER_00-x123"] == "superseded"


def test_supersede_keeps_empty_plain_cluster(db):
    """Обычную pyannote-метку без фрагментов без оператора не закрываем."""
    _mk_job(121, [(0.0, 5.0, None, "SPEAKER_00")])
    _add_review(121, "SPEAKER_01")
    from mnema.core.db import get_session
    from mnema.worker.tasks import _supersede_empty_reviews
    with get_session() as s:
        assert _supersede_empty_reviews(s, 121) == 0
        s.commit()
    assert _reviews(121)["SPEAKER_01"] == "pending"


def test_supersede_ignores_cluster_with_segments(db):
    _mk_job(122, [(0.0, 5.0, None, "SPEAKER_00-x9")])
    _add_review(122, "SPEAKER_00-x9")
    from mnema.core.db import get_session
    from mnema.worker.tasks import _supersede_empty_reviews
    with get_session() as s:
        assert _supersede_empty_reviews(s, 122) == 0
        s.commit()
    assert _reviews(122)["SPEAKER_00-x9"] == "pending"


# ---- env-конфигурации ---------------------------------------------------------

def test_seg_step_default_zero(monkeypatch):
    from mnema.core.diarize import _seg_step
    monkeypatch.delenv("DIAR_SEG_STEP", raising=False)
    assert _seg_step() == 0.0


def test_seg_step_value_and_garbage(monkeypatch):
    from mnema.core.diarize import _seg_step
    monkeypatch.setenv("DIAR_SEG_STEP", "0.5")
    assert _seg_step() == 0.5
    monkeypatch.setenv("DIAR_SEG_STEP", "abc")
    assert _seg_step() == 0.0
    monkeypatch.setenv("DIAR_SEG_STEP", "-1")
    assert _seg_step() == 0.0


def test_embed_min_s(monkeypatch):
    from mnema.worker.tasks import _embed_min_s
    monkeypatch.delenv("EMBED_MIN_S", raising=False)
    assert _embed_min_s() == 0.8
    monkeypatch.setenv("EMBED_MIN_S", "1.0")
    assert _embed_min_s() == 1.0
    monkeypatch.setenv("EMBED_MIN_S", "x")
    assert _embed_min_s() == 0.8


def test_phrase_threshold_env(monkeypatch):
    from mnema.worker.tasks import (_phrase_keep_cos, _phrase_match_cos,
                                    _phrase_verify_min_s)
    monkeypatch.delenv("PHRASE_KEEP_COS", raising=False)
    monkeypatch.delenv("PHRASE_MATCH_COS", raising=False)
    monkeypatch.delenv("PHRASE_VERIFY_MIN_S", raising=False)
    assert (_phrase_keep_cos(), _phrase_match_cos(), _phrase_verify_min_s()) \
        == (0.30, 0.45, 1.0)
    monkeypatch.setenv("PHRASE_KEEP_COS", "0.4")
    monkeypatch.setenv("PHRASE_MATCH_COS", "0.5")
    monkeypatch.setenv("PHRASE_VERIFY_MIN_S", "2")
    assert (_phrase_keep_cos(), _phrase_match_cos(), _phrase_verify_min_s()) \
        == (0.4, 0.5, 2.0)
    monkeypatch.setenv("PHRASE_KEEP_COS", "junk")
    assert _phrase_keep_cos() == 0.30


# ---- перенос фразы в синтетический подкластер -------------------------------

def _mk_job_full(job_id, segs_spec, turns=None):
    """как _mk_job, но с engine/confidence и diar_turns для проверки
    наследования и синхронизации с turns."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        s.add(Job(id=job_id, topic="t", status="processing", source="upload",
                  diar_turns=turns))
        ids = []
        for t0, t1, parts, label in segs_spec:
            seg = Segment(job_id=job_id, t_start=t0, t_end=t1,
                          speaker_id=label, diar_label=label,
                          text=" ".join(p["t"] for p in (parts or [])),
                          asr_json=parts, engine="test-engine", confidence=0.77)
            s.add(seg)
            s.flush()
            ids.append(seg.id)
        s.commit()
        return ids


def test_new_segments_inherit_engine_and_confidence(db, monkeypatch):
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job_full(140, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                                   {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    _resort(140, {"SPEAKER_00": [1.0, 0.0]})
    segs = _all_segs(140)
    assert len(segs) == 2
    for sx in segs:
        assert sx.engine == "test-engine"
        assert sx.confidence == 0.77


def test_resort_updates_diar_turns(db, monkeypatch):
    """Перенесённая фраза отпечатана в turns: окно чужой фразы с меткой
    базы заменено; вне окна turns не изменилось (регрессия рассогласования
    с expand_segments при рендере)."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    turns = [[0.0, 6.0, "SPEAKER_00"]]
    _mk_job_full(141, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                                   {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")],
                 turns=turns)
    _resort(141, {"SPEAKER_00": [1.0, 0.0]})
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    with get_session() as s:
        new_label = s.scalars(select(Segment.speaker_id).where(
            Segment.job_id == 141,
            Segment.speaker_id.like("SPEAKER_00-p%"))).first()
        jt = s.get(Job, 141).diar_turns
    assert [list(t) for t in jt] == [[0.0, 4.0, "SPEAKER_00"],
                                     [4.0, 6.0, new_label]]


def test_apply_turn_edits_shape():
    from mnema.worker.tasks import _apply_turn_edits
    turns = [[0.0, 10.0, "SPEAKER_00"],
             [12.0, 20.0, "SPEAKER_01"]]
    # перенос [2,4) в B: разрез + вставка; чужой turn (SPEAKER_01) нетронут;
    # перенос на чужой turn (from=SPEAKER_00, внешнее покрытие) не меняет его
    out = _apply_turn_edits(turns, [(2.0, 4.0, "B", "SPEAKER_00"),
                                    (15.0, 16.0, "B", "SPEAKER_00")])
    assert out == [[0.0, 2.0, "SPEAKER_00"], [2.0, 4.0, "B"],
                   [4.0, 10.0, "SPEAKER_00"],
                   [12.0, 20.0, "SPEAKER_01"]]


def test_apply_turn_edits_empty_and_garbage():
    from mnema.worker.tasks import _apply_turn_edits
    assert _apply_turn_edits(None, [(1, 2, "B", "A")]) == []
    assert _apply_turn_edits([[0.0, 1.0, "A"]], []) == [[0.0, 1.0, "A"]]


# ---- in-process fast path extract_wav_slice ----------------------------------

def test_wav_slice_inproc_fast_path(tmp_path, monkeypatch):
    """PCM16 mono 16k режется без субпроцесса ffmpeg."""
    import struct
    import wave as wv
    from mnema.core.vad import extract_wav_slice
    src = tmp_path / "a.wav"
    with wv.open(str(src), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(struct.pack(f"<{16000 * 10}h",
                                  *[(i % 700) - 350 for i in range(16000 * 10)]))
    monkeypatch.setattr("mnema.core.audio.run",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("ffmpeg vyvany na PCM16 16k mono")))
    dst = tmp_path / "b.wav"
    extract_wav_slice(src, 2.0, 4.0, dst)
    with wv.open(str(dst)) as w:
        assert w.getnframes() == 16000 * 2
        data = w.readframes(w.getnframes())
    # соответствующий кусок источника
    with wv.open(str(src)) as w:
        w.setpos(2 * 16000)
        want = w.readframes(2 * 16000)
    assert data == want


def test_wav_slice_falls_back_for_foreign_format(tmp_path):
    """Не 16k/mono/PCM16 — fast path отпускает (возврат False), прочие layout
    идут через ffmpeg-ветку: проверяет лишь что он ничего не пишет ложно
    и не падает на проверке формата."""
    import wave as wv
    from mnema.core.vad import _wav_slice_inproc
    src = tmp_path / "a.wav"
    with wv.open(str(src), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
        w.writeframes(b"\0" * 1000)
    assert _wav_slice_inproc(src, 0.0, 0.5, tmp_path / "b.wav") is False
    assert _wav_slice_inproc(tmp_path / "net.wav", 0.0, 0.5,
                             tmp_path / "b.wav") is False


# ---- центроиды из эмбеддингов разной размерности -----------------------------

def test_centroid_from_embeddings_uses_modal_dimension():
    """Смешанные размерности: берём самую частую, чужие отбрасываем."""
    from mnema.core.speaker_match import centroid_from_embeddings
    assert centroid_from_embeddings([[1.0, 2.0], [3.0, 4.0, 5.0],
                                     [5.0, 6.0]]) == [3.0, 4.0]


def test_centroid_from_embeddings_tie_keeps_first_dimension():
    from mnema.core.speaker_match import centroid_from_embeddings
    assert centroid_from_embeddings([[1.0, 2.0], [3.0, 4.0, 5.0]]) == [1.0, 2.0]


def test_centroid_from_embeddings_empty_and_none():
    from mnema.core.speaker_match import centroid_from_embeddings
    assert centroid_from_embeddings([]) is None
    assert centroid_from_embeddings([[], []]) is None


def test_mixed_dimension_phrase_vectors_do_not_break_resort(db, monkeypatch):
    """Разные размерности эмбеддингов в одном новом кластере не дают
    IndexError: центроид считается по модальной размерности."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0, 0.0],
                                     (7.0, 9.0): [0.0, 1.0]})
    _mk_job(150, [(0.0, 9.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"},
                              {"s": 7.0, "e": 9.0, "t": "c"}],
                  "SPEAKER_00")])
    n = _resort(150, {"SPEAKER_00": [1.0, 0.0]})
    assert n == 1
    segs = _all_segs(150)
    assert len(segs) == 2
    assert segs[0].text == "a"
    assert segs[1].speaker_id.startswith("SPEAKER_00-p")
    assert segs[1].text == "b c"


# ---- вызовы `_phrase_resort` из внутри `_run_speaker` -----------------------

def test_run_speaker_invokes_resort(db, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment, SessionEvent
    pid_a = None
    with get_session() as s:
        from mnema.core.models import VoiceProfile
        v = VoiceProfile(employee_name="Dokladchik D.D.",
                         consent_ts=dt.datetime.now(dt.timezone.utc))
        s.add(v)
        s.commit()
        pid_a = v.id
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 8.0): [0.0, 1.0]})
    # два «кластера» из «диаризации»: второго нет в сегментах — уточнённая
    # фраза уйдёт в синтетический подкластер
    ids = _mk_job(130, [(0.0, 8.0, [{"s": 1.0, "e": 3.0, "t": "moya"},
                                    {"s": 4.0, "e": 8.0, "t": "ne moya"}],
                        "SPEAKER_00")])
    # H3: asr-ветка уже закоммитила asr_json (событие asr_done) — иначе
    # resort теперь откладывается до backfill (см. phrase_resort_wait)
    with get_session() as s:
        s.add(SessionEvent(job_id=130, event="asr_done",
                           detail="движок: fake"))
        s.commit()
    import mnema.core.speaker as sp
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None:
                        ([1.0, 0.0] if segs and segs[0].speaker_id == "SPEAKER_00"
                         else None))

    class P:
        id = pid_a
        employee_name = "Dokladchik D.D."
        match_stats = None

    monkeypatch.setattr(sp, "match_cluster",
                        lambda emb: ("auto", P(), 0.9) if emb == [1.0, 0.0]
                        else ("unresolved", None, 0.0))
    from mnema.worker.tasks import _run_speaker
    _run_speaker(130)
    segs = _all_segs(130)
    assert len(segs) == 2
    assert segs[0].speaker_name == "Dokladchik D.D."
    assert segs[1].speaker_id.startswith("SPEAKER_00-p")
    assert segs[1].needs_review is True
    with get_session() as s:
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 130,
            SessionEvent.event == "phrase_resort")).first() is not None
        rv = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == 130,
            ReviewRequest.cluster_label == segs[1].speaker_id)).first()
        assert rv is not None and rv.status == "pending"


# ---- H3: гонка speaker/asr — дефер resort и backfill ------------------------

def _resort_env(db, monkeypatch, job_id):
    """Минимальный сценарий resort: один VAD-сегмент с двумя фразами, фраза
    (4.0, 6.0) звучит как другой голос (уходит в синтетический кластер)."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(job_id, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "moya fraza"},
                                 {"s": 4.0, "e": 6.0, "t": "chuuzaya"}],
                      "SPEAKER_00")])


def _unresolved_matching(monkeypatch):
    import mnema.core.speaker as sp
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None: [1.0, 0.0])
    monkeypatch.setattr(sp, "match_cluster",
                        lambda emb: ("unresolved", None, 0.0))


def test_run_speaker_defers_resort_without_asr_done(db, monkeypatch):
    """H3: speaker-ветка дошла до resort раньше, чем asr-ветка закоммитила
    asr_json (нет события asr_done). Resort откладывается с событием
    phrase_resort_wait вместо прежнего молчаливого no-op."""
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker.tasks import _run_speaker
    _resort_env(db, monkeypatch, 140)
    _unresolved_matching(monkeypatch)
    _run_speaker(140)
    assert len(_all_segs(140)) == 1, "resort не должен применяться до asr_done"
    with get_session() as s:
        waits = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 140,
            SessionEvent.event == "phrase_resort_wait")).all()
        assert len(waits) == 1
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 140,
            SessionEvent.event == "phrase_resort")).first() is None


def test_resort_backfill_applies_deferred_resort(db, monkeypatch):
    """H3: backfill-проход (run_phrase_backfill) после asr_done доводит
    отложенный resort: фраза переносится, событие phrase_resort пишется."""
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker.tasks import _run_speaker
    from mnema.core.speaker_match import resort_backfill
    _resort_env(db, monkeypatch, 141)
    _unresolved_matching(monkeypatch)
    _run_speaker(141)  # дефер + phrase_resort_wait
    assert len(_all_segs(141)) == 1
    # asr-ветка закончилась (asr_done коммитится вместе с asr_json)
    with get_session() as s:
        s.add(SessionEvent(job_id=141, event="asr_done", detail="движок: fake"))
        s.commit()
    resort_backfill(141)
    segs = _all_segs(141)
    assert len(segs) == 2
    assert segs[1].speaker_id == "SPEAKER_00-p%s" % segs[0].id
    assert segs[1].text == "chuuzaya"
    with get_session() as s:
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 141,
            SessionEvent.event == "phrase_resort")).first() is not None
        # one-shot (аудит 12.2026): wait-событие снято — повторный backfill
        # не повторит resort (лишние embeddings)
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 141,
            SessionEvent.event == "phrase_resort_wait")).first() is None


def test_resort_backfill_is_one_shot(db, monkeypatch):
    """Аудит 12.2026: повторный backfill после успешного первого — no-op
    (wait-событие удалено), сегменты не пересоздаются."""
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker.tasks import _run_speaker
    from mnema.core.speaker_match import resort_backfill
    _resort_env(db, monkeypatch, 144)
    _unresolved_matching(monkeypatch)
    _run_speaker(144)
    with get_session() as s:
        s.add(SessionEvent(job_id=144, event="asr_done", detail=""))
        s.commit()
    resort_backfill(144)
    n_first = len(_all_segs(144))
    resort_backfill(144)
    assert len(_all_segs(144)) == n_first


def test_resort_backfill_noop_without_wait_event(db, monkeypatch):
    """Без гонки (первый проход сделал resort или wait-события нет)
    backfill — дешёвый no-op."""
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.core.speaker_match import resort_backfill
    _resort_env(db, monkeypatch, 142)
    with get_session() as s:
        s.add(SessionEvent(job_id=142, event="asr_done", detail=""))
        s.commit()
    resort_backfill(142)
    assert len(_all_segs(142)) == 1
    with get_session() as s:
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 142,
            SessionEvent.event == "phrase_resort")).first() is None


def test_resort_backfill_skips_when_not_processing(db, monkeypatch):
    """Гард статуса: job не в processing (отменён/завершён) — backfill no-op."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent
    from mnema.core.speaker_match import resort_backfill
    _resort_env(db, monkeypatch, 143)
    with get_session() as s:
        j = s.get(Job, 143)
        j.status = "done"
        s.add(SessionEvent(job_id=143, event="phrase_resort_wait", detail=""))
        s.commit()
    resort_backfill(143)
    assert len(_all_segs(143)) == 1
    with get_session() as s:
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 143,
            SessionEvent.event == "phrase_resort")).first() is None


def test_run_phrase_backfill_task_swallows_error(db, monkeypatch):
    """Задача run_phrase_backfill не роняет job: сбой пишется событием
    phrase_backfill_error, исключение не выходит наружу (RQ не отметит
    ветку упавшей)."""
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker.tasks import run_phrase_backfill

    def boom(job_id):
        raise RuntimeError("embedding backend down")

    monkeypatch.setattr("mnema.core.speaker_match.resort_backfill", boom)
    _resort_env(db, monkeypatch, 144)
    run_phrase_backfill(144)  # не бросает
    with get_session() as s:
        ev = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 144,
            SessionEvent.event == "phrase_backfill_error")).first()
        assert ev is not None and "embedding backend" in (ev.detail or "")


def test_orchestrate_rq_enqueues_backfill_and_join_depends_on_it(monkeypatch):
    """H3: в rq-режиме run_orchestrate ставит run_phrase_backfill после
    asr и speaker, а run_join зависит и от backfill — иначе resort мог бы
    опоздать к стенограмме."""
    from mnema.worker import tasks as T
    from mnema.core import queue as Q

    captured = []
    returned = []

    def fake_enqueue(name, func, *args, depends_on=None, **kw):
        job = {"name": name, "n": len(captured)}
        captured.append((name, func, args, depends_on))
        returned.append(job)
        return job

    monkeypatch.setattr(Q, "get_queue", lambda name: (object(), "rq"))
    monkeypatch.setattr(Q, "enqueue_job", fake_enqueue)
    monkeypatch.setattr(T, "run_prep", lambda job_id: [])
    T.run_orchestrate(501)
    assert [c[1] for c in captured] == [
        "mnema.worker.tasks.run_asr_text",
        "mnema.worker.tasks.run_speaker_id",
        "mnema.worker.tasks.run_phrase_backfill",
        "mnema.worker.tasks.run_join",
    ]
    ja, js, jb = returned[0], returned[1], returned[2]
    assert captured[2][3] == [ja, js], "backfill — после ОБЕИХ веток"
    assert captured[3][3] == [ja, js, jb], "join ждёт и backfill"
    assert captured[2][0] == "speaker" and captured[3][0] == "structure"


# ---- исключённые сегменты на rematch (аудит 12.2026, P2) --------------------

def test_build_centroids_skips_excluded(db, monkeypatch):
    """Регресс 12.2026: _build_centroids обязан НЕ читать excluded-сегменты —
    иначе их аудио попадает в центроид при перерасчёте, а pass-2 перезапишет
    отметку исключения (multi_voice/unresolved поверх operator's state)."""
    from pathlib import Path
    import mnema.core.speaker_match as sm
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    ids = _mk_job(140, [(0.0, 5.0, [{"s": 0.0, "e": 5.0, "t": "chisto"}],
                         "SPEAKER_00"),
                        (5.0, 9.0, [{"s": 5.0, "e": 9.0, "t": "shum"}],
                         "SPEAKER_01")])
    with get_session() as s:
        seg = s.get(Segment, ids[1])
        seg.excluded = True
        seg.speaker_source = "excluded"
        s.commit()
    seen: list[int] = []

    def fake_cluster(wav, segs, turns=None):
        seen.extend(x.id for x in segs)
        return [1.0, 0.0]

    monkeypatch.setattr(sm, "cluster_embedding", fake_cluster)
    with get_session() as s:
        by_cluster, centroids, turns = sm._build_centroids(
            s, 140, Path("/unused.wav"), set())
    assert list(by_cluster) == ["SPEAKER_00"]
    assert seen == [ids[0]]
    with get_session() as s:
        seg = s.get(Segment, ids[1])
        assert seg.speaker_source == "excluded"
        assert seg.diar_label == "SPEAKER_01"


def test_phrase_verify_off_words_understood(db, monkeypatch):
    """Регресс 12.2026: PHRASE_VERIFY читался сравнением == "0" — 'false'/
    'off'/'no' не отключали перепроверку. Теперь через get_bool (единая
    семантика булевых env)."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    monkeypatch.setenv("PHRASE_VERIFY", "false")
    _mk_job(141, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    assert _resort(141, {"SPEAKER_00": [1.0, 0.0]}) == 0
    assert len(_all_segs(141)) == 1


def test_resort_backfill_keeps_wait_on_resort_error(db, monkeypatch):
    """Аудит 12.2026: если phrase_resort упал (транзиентная ошибка), wait-
    событие НЕ удаляется — повторный backfill должен иметь шанс."""
    from mnema.core import speaker_match
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker.tasks import _run_speaker
    _resort_env(db, monkeypatch, 145)
    _unresolved_matching(monkeypatch)
    _run_speaker(145)  # дефер + phrase_resort_wait
    with get_session() as s:
        s.add(SessionEvent(job_id=145, event="asr_done", detail=""))
        s.commit()

    def boom(*a, **k):
        raise RuntimeError("embedding blip")

    monkeypatch.setattr(speaker_match, "phrase_resort", boom)
    speaker_match.resort_backfill(145)
    assert len(_all_segs(145)) == 1
    with get_session() as s:
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 145,
            SessionEvent.event == "phrase_resort_wait")).first() is not None
        assert s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 145,
            SessionEvent.event == "phrase_resort")).first() is None


def test_resort_backfill_keeps_wait_when_asr_not_committed(db, monkeypatch):
    """Если к моменту backfill asr_done всё ещё нет, _resort_pass ставит
    новый wait и НЕ удаляет wait-события (старый и новый остаются)."""
    from mnema.core import speaker_match
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.worker.tasks import _run_speaker
    _resort_env(db, monkeypatch, 146)
    _unresolved_matching(monkeypatch)
    _run_speaker(146)  # wait-событие первого прохода
    speaker_match.resort_backfill(146)
    assert len(_all_segs(146)) == 1
    with get_session() as s:
        waits = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == 146,
            SessionEvent.event == "phrase_resort_wait")).all()
        assert len(waits) >= 1


def test_variation_phrase_not_split_by_new_cos(db, monkeypatch):
    """P1.9: фраза с cos 0.2 к базе — вариация/каналовая шумность своего же
    голоса, а не новый кластер (PHRASE_NEW_COS=0.15)."""
    import math as _m
    monkeypatch.delenv("PHRASE_NEW_COS", raising=False)
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.2, _m.sqrt(1 - 0.04)]})
    _mk_job(150, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    assert _resort(150, {"SPEAKER_00": [1.0, 0.0]}) == 0
    assert len(_all_segs(150)) == 1


def test_very_different_phrase_still_new_cluster(db, monkeypatch):
    monkeypatch.delenv("PHRASE_NEW_COS", raising=False)
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    _mk_job(151, [(0.0, 6.0, [{"s": 1.0, "e": 3.0, "t": "a"},
                              {"s": 4.0, "e": 6.0, "t": "b"}], "SPEAKER_00")])
    assert _resort(151, {"SPEAKER_00": [1.0, 0.0]}) == 1
