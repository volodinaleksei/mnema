"""Пословная резка ASR-фраз на границах смены говорящего (B + C).

При частых перебиваниях смена голоса попадает внутрь одной ASR-фразы:
пословные таймстампы (asr_json[].w) + diar turns режут её на реплики
разных говорящих. TurnTimeline — быстрый индекс покрытия;
_phrase_resort дополнительно обрабатывает multi_voice строки.
"""
import os
from types import SimpleNamespace

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-wordsplit")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-wordsplit")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-wordsplit.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""

import pytest  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402


# ---- TurnTimeline -----------------------------------------------------------

def test_timeline_matches_dominant_label():
    from mnema.core.diarize import TurnTimeline, _dominant_label
    turns = [[0.0, 5.0, "A"], [3.0, 8.0, "B"], [7.0, 10.0, "A"],
             [12.0, 14.0, "C"]]
    tl = TurnTimeline(turns)
    for t0, t1 in [(0, 10), (2, 6), (3, 8), (7, 9), (11, 13), (0, 14),
                   (5, 7), (13, 15), (-1, 2), (9, 12)]:
        lbl, ratio = tl.dominant(t0, t1)
        want_lbl, want_ratio = _dominant_label(turns, t0, t1)
        assert lbl == want_lbl
        assert ratio == pytest.approx(want_ratio, abs=1e-9)


def test_timeline_empty_turns():
    from mnema.core.diarize import TurnTimeline
    assert TurnTimeline([]).dominant(0, 5) == (None, 0.0)


def test_timeline_zero_length_turn():
    from mnema.core.diarize import TurnTimeline
    assert TurnTimeline([[1.0, 1.0, "A"]]).dominant(0, 5) == (None, 0.0)


def test_timeline_partial_coverage_ratio():
    from mnema.core.diarize import TurnTimeline
    tl = TurnTimeline([[2.0, 4.0, "A"]])
    lbl, ratio = tl.dominant(0.0, 8.0)
    assert lbl == "A"
    assert ratio == pytest.approx(0.25)


def test_timeline_query_outside_coverage():
    from mnema.core.diarize import TurnTimeline
    tl = TurnTimeline([[2.0, 4.0, "A"]])
    assert tl.dominant(5.0, 9.0) == (None, 0.0)


# ---- split_parts_by_turns ---------------------------------------------------

def _part(s, e, t, words=None):
    p = {"s": s, "e": e, "t": t}
    if words is not None:
        p["w"] = words
    return p


def _w(s, e, t):
    return {"s": s, "e": e, "t": t}


TURNS_AB = [[0.0, 4.0, "SPEAKER_00"], [4.0, 8.0, "SPEAKER_01"]]


def _mixed_part():
    return _part(0.5, 7.0, "moya fraza chuzhaya tozhe",
                 [_w(0.5, 2.5, "moya"), _w(2.6, 3.9, "fraza"),
                  _w(4.1, 5.5, "chuzhaya"), _w(5.6, 7.0, "tozhe")])


def test_split_parts_without_words_untouched():
    from mnema.core.coalesce import split_parts_by_turns
    from mnema.core.diarize import TurnTimeline
    parts = [_part(0.5, 3.9, "moya fraza"), _part(4.1, 7.0, "chuzhaya")]
    tl = TurnTimeline(TURNS_AB)
    assert split_parts_by_turns(parts, tl, 0.35) == parts


def test_split_parts_single_speaker_untouched():
    from mnema.core.coalesce import split_parts_by_turns
    from mnema.core.diarize import TurnTimeline
    p = _part(0.5, 3.9, "moya fraza",
              [_w(0.5, 2.5, "moya"), _w(2.6, 3.9, "fraza")])
    tl = TurnTimeline([[0.0, 10.0, "SPEAKER_00"]])
    assert split_parts_by_turns([p], tl, 0.35) == [p]


def test_split_parts_two_speakers():
    from mnema.core.coalesce import split_parts_by_turns
    from mnema.core.diarize import TurnTimeline
    tl = TurnTimeline(TURNS_AB)
    out = split_parts_by_turns([_mixed_part()], tl, 0.35)
    assert len(out) == 2
    assert out[0] == {"s": 0.5, "e": 3.9, "t": "moya fraza"}
    assert out[1] == {"s": 4.1, "e": 7.0, "t": "chuzhaya tozhe"}


def test_split_parts_alternating_voices():
    from mnema.core.coalesce import split_parts_by_turns
    from mnema.core.diarize import TurnTimeline
    turns = [[0.0, 5.0, "A"], [5.0, 6.0, "B"], [6.0, 10.0, "A"]]
    p = _part(0.5, 9.5, "a b a",
              [_w(0.5, 4.9, "a"), _w(5.1, 5.9, "b"), _w(6.1, 9.5, "a")])
    out = split_parts_by_turns([p], TurnTimeline(turns), 0.35)
    assert [x["t"] for x in out] == ["a", "b", "a"]


def test_split_parts_low_coverage_word_stays_base():
    from mnema.core.coalesce import split_parts_by_turns
    from mnema.core.diarize import TurnTimeline
    # чужой turn покрывает слово лишь на 0.2 из 1.0 (< 0.35) — не режем
    turns = [[0.0, 10.0, "A"], [5.0, 5.2, "B"]]
    p = _part(0.5, 9.5, "a b",
              [_w(0.5, 4.9, "a"), _w(5.0, 6.0, "b")])
    out = split_parts_by_turns([p], TurnTimeline(turns), 0.35)
    assert out == [p]


def test_split_parts_garbage_word_times_kept():
    from mnema.core.coalesce import split_parts_by_turns
    from mnema.core.diarize import TurnTimeline
    p = _part(0.5, 7.0, "a b", [{"s": "junk", "e": None, "t": "a"},
                                _w(4.1, 7.0, "b")])
    tl = TurnTimeline(TURNS_AB)
    out = split_parts_by_turns([p], tl, 0.35)
    assert out == [p]


def test_word_split_kill_switch(monkeypatch):
    from mnema.core.coalesce import word_split_enabled
    monkeypatch.delenv("DIAR_WORD_SPLIT", raising=False)
    assert word_split_enabled() is True
    monkeypatch.setenv("DIAR_WORD_SPLIT", "0")
    assert word_split_enabled() is False


def test_word_split_kill_switch_understands_false(monkeypatch):
    """Аудит 12.2026: раньше отключало только "0" — "false"/"off"/"no"/""
    молча оставались включёнными."""
    from mnema.core.coalesce import word_split_enabled, split_turns_enabled
    for value in ("false", "off", "no", "", "Off", "FALSE"):
        monkeypatch.setenv("DIAR_WORD_SPLIT", value)
        assert word_split_enabled() is False, value
    for value in ("1", "true", "yes", "on", "YES"):
        monkeypatch.setenv("DIAR_WORD_SPLIT", value)
        assert word_split_enabled() is True, value
    monkeypatch.delenv("COALESCE_SPLIT_TURNS", raising=False)
    assert split_turns_enabled() is True
    monkeypatch.setenv("COALESCE_SPLIT_TURNS", "false")
    assert split_turns_enabled() is False


# ---- expand_segments: пословная резка при рендере --------------------------

def _line_with_words():
    return SimpleNamespace(
        t_start=0.0, t_end=10.0, text="moya fraza chuzhaya tozhe",
        asr_json=[_mixed_part()], speaker_id="SPEAKER_00",
        diar_label="SPEAKER_00", speaker_name=None, needs_review=False,
        speaker_source=None)


def test_expand_splits_single_part_by_words():
    from mnema.core.coalesce import expand_segments
    out = expand_segments([_line_with_words()], TURNS_AB)
    assert len(out) == 2
    assert out[0].speaker_id == "SPEAKER_00"
    assert out[0].text == "moya fraza"
    assert (out[0].t_start, out[0].t_end) == (0.5, 3.9)
    assert out[1].speaker_id == "SPEAKER_01"
    assert out[1].text == "chuzhaya tozhe"
    assert (out[1].t_start, out[1].t_end) == (4.1, 7.0)
    assert out[1].needs_review is True


def test_expand_word_split_disabled_keeps_line(monkeypatch):
    from mnema.core.coalesce import expand_segments
    monkeypatch.setenv("DIAR_WORD_SPLIT", "0")
    line = _line_with_words()
    assert expand_segments([line], TURNS_AB) == [line]


def test_expand_word_split_single_speaker_keeps_line():
    from mnema.core.coalesce import expand_segments
    line = _line_with_words()
    out = expand_segments([line], [[0.0, 10.0, "SPEAKER_00"]])
    assert out == [line]


def test_expand_phrase_level_regression_without_words():
    """Старое поведение: фразы без слов режутся по границам parts."""
    from mnema.core.coalesce import expand_segments
    line = SimpleNamespace(
        t_start=0.0, t_end=15.0, text="pervaya vtornaya",
        asr_json=[_part(0.5, 8.5, "pervaya"), _part(9.4, 14.5, "vtornaya")],
        speaker_id="SPEAKER_00", diar_label="SPEAKER_00", speaker_name=None,
        needs_review=False, speaker_source=None)
    turns = [[0.0, 9.0, "SPEAKER_00"], [9.0, 15.0, "SPEAKER_01"]]
    out = expand_segments([line], turns)
    assert len(out) == 2
    assert [p.speaker_id for p in out] == ["SPEAKER_00", "SPEAKER_01"]


# ---- ASR: сбор пословных таймстампов ---------------------------------------

def _ws(start, end, word):
    return SimpleNamespace(start=start, end=end, word=word)


def test_whisper_seg_dict_collects_words():
    from mnema.core.asr_client import _whisper_seg_dict
    s = SimpleNamespace(start=0.0, end=2.0, text="privet mir",
                        avg_logprob=-0.1,
                        words=[_ws(0.0, 1.0, " privet"), _ws(1.0, 2.0, " mir")])
    d = _whisper_seg_dict(s)
    assert d["words"] == [{"start": 0.0, "end": 1.0, "word": "privet"},
                          {"start": 1.0, "end": 2.0, "word": "mir"}]


def test_whisper_seg_dict_invalid_word_drops_words():
    from mnema.core.asr_client import _whisper_seg_dict
    s = SimpleNamespace(start=0.0, end=2.0, text="privet mir",
                        avg_logprob=None,
                        words=[_ws(None, 1.0, "privet"), _ws(1.0, 2.0, "mir")])
    assert "words" not in _whisper_seg_dict(s)


def test_whisper_seg_dict_single_word_drops_words():
    from mnema.core.asr_client import _whisper_seg_dict
    s = SimpleNamespace(start=0.0, end=1.0, text="privet",
                        avg_logprob=None, words=[_ws(0.0, 1.0, "privet")])
    assert "words" not in _whisper_seg_dict(s)


def test_whisper_seg_dict_without_words_attr():
    from mnema.core.asr_client import _whisper_seg_dict
    s = SimpleNamespace(start=0.0, end=1.0, text="privet", avg_logprob=None)
    assert "words" not in _whisper_seg_dict(s)


def test_map_verbose_attaches_words_to_parts():
    from mnema.core.asr_client import _map_verbose_to_segments
    payload = {"segments": [{"start": 0.5, "end": 3.0, "text": "a b",
                             "words": [{"word": "a", "start": 0.5, "end": 1.5},
                                       {"word": "b", "start": 1.6, "end": 3.0}]}],
               "language": "ru"}
    out = _map_verbose_to_segments(payload, [{"t_start": 0.0, "t_end": 5.0}])
    assert out[0]["parts"][0]["w"] == [{"s": 0.5, "e": 1.5, "t": "a"},
                                       {"s": 1.6, "e": 3.0, "t": "b"}]


def test_map_verbose_invalid_words_no_w():
    from mnema.core.asr_client import _map_verbose_to_segments
    payload = {"segments": [{"start": 0.5, "end": 3.0, "text": "a b",
                             "words": [{"word": "a", "start": None, "end": 1.5},
                                       {"word": "b", "start": 1.6, "end": 3.0}]}],
               "language": "ru"}
    out = _map_verbose_to_segments(payload, [{"t_start": 0.0, "t_end": 5.0}])
    assert "w" not in out[0]["parts"][0]


def test_retrofit_punctuation_writes_words():
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {"text": "Privet, mir.",
               "segments": [{"start": 0.0, "end": 2.0, "text": "privet mir",
                             "words": [{"word": "privet", "start": 0.0, "end": 1.0},
                                       {"word": "mir", "start": 1.0, "end": 2.0}]}]}
    out = _retrofit_punctuation(payload)
    seg = out["segments"][0]
    assert seg["text"] == "Privet, mir."
    assert [w["word"] for w in seg["words"]] == ["Privet,", "mir."]


def test_retrofit_punctuation_without_words_regression():
    from mnema.core.asr_client import _retrofit_punctuation
    payload = {"text": "Privet, mir.",
               "segments": [{"start": 0.0, "end": 2.0, "text": "privet mir"}]}
    out = _retrofit_punctuation(payload)
    assert out["segments"][0]["text"] == "Privet, mir."
    assert "words" not in out["segments"][0]


# ---- DB-fixture для resort/rebase (как в test_phrase_resort) ----------------

@pytest.fixture()
def db(monkeypatch, tmp_path):
    import mnema.core.models  # noqa: F401
    engine = create_engine(f"sqlite:///{tmp_path}/mnema-test.db",
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    yield engine


def _mk_job(job_id, segs_spec, turns=None):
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
                          asr_json=parts)
            s.add(seg)
            s.flush()
            ids.append(seg.id)
        s.commit()
        return ids


def _script_embeddings(monkeypatch, table):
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


def _set_source(job_id, seg_id, source, needs_review=True):
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    with get_session() as s:
        seg = s.get(Segment, seg_id)
        seg.speaker_source = source
        seg.needs_review = needs_review
        s.commit()


# ---- _phrase_resort: пословная резка ---------------------------------------

def test_resort_splits_single_part_by_words(db, monkeypatch):
    _script_embeddings(monkeypatch, {(0.5, 3.9): [1.0, 0.0],
                                     (4.1, 7.0): [0.0, 1.0]})
    _mk_job(200, [(0.0, 8.0, [_mixed_part()], "SPEAKER_00")], turns=TURNS_AB)
    n = _resort(200, {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]})
    assert n == 1
    segs = _all_segs(200)
    assert len(segs) == 2
    assert segs[0].text == "moya fraza"
    assert segs[0].speaker_id == "SPEAKER_00"
    assert segs[1].text == "chuzhaya tozhe"
    assert segs[1].speaker_id == "SPEAKER_01"
    assert (segs[1].t_start, segs[1].t_end) == (4.1, 7.0)


def test_resort_short_interjection_uses_turn_label(db, monkeypatch):
    """Короткая вставка (< PHRASE_VERIFY_MIN_S) не дослушивается, но
    получает метку из diar turns, а не базы строки."""
    _script_embeddings(monkeypatch, {(0.5, 4.9): [1.0, 0.0],
                                     (6.1, 9.5): [1.0, 0.0]})
    turns = [[0.0, 5.0, "SPEAKER_00"], [5.0, 6.0, "SPEAKER_01"],
             [6.0, 10.0, "SPEAKER_00"]]
    p = _part(0.5, 9.5, "dlinnaya fraza da prodolzhenie",
              [_w(0.5, 2.5, "dlinnaya"), _w(2.6, 4.9, "fraza"),
               _w(5.1, 5.9, "da"), _w(6.1, 9.5, "prodolzhenie")])
    _mk_job(201, [(0.0, 10.0, [p], "SPEAKER_00")], turns=turns)
    n = _resort(201, {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]})
    assert n == 2
    segs = _all_segs(201)
    assert [x.text for x in segs] == ["dlinnaya fraza", "da", "prodolzhenie"]
    assert segs[1].speaker_id == "SPEAKER_01"
    assert (segs[1].t_start, segs[1].t_end) == (5.1, 5.9)


def test_resort_word_split_disabled_keeps_coarse(db, monkeypatch):
    monkeypatch.setenv("DIAR_WORD_SPLIT", "0")
    _script_embeddings(monkeypatch, {(0.5, 7.0): [1.0, 0.0]})
    _mk_job(202, [(0.0, 8.0, [_mixed_part()], "SPEAKER_00")], turns=TURNS_AB)
    # одна часть -> резки нет, строка не тронута
    assert _resort(202, {"SPEAKER_00": [1.0, 0.0]}) == 0
    assert len(_all_segs(202)) == 1


# ---- _phrase_resort: multi_voice (часть C) -----------------------------------

def test_resort_multi_voice_resorted_and_flag_cleared(db, monkeypatch):
    _script_embeddings(monkeypatch, {(0.5, 3.9): [1.0, 0.0],
                                     (4.1, 7.0): [0.0, 1.0]})
    ids = _mk_job(203, [(0.0, 8.0, [_mixed_part()], "SPEAKER_00")],
                  turns=TURNS_AB)
    _set_source(203, ids[0], "multi_voice")
    n = _resort(203, {"SPEAKER_00": [1.0, 0.0], "SPEAKER_01": [0.0, 1.0]})
    assert n == 1
    segs = _all_segs(203)
    assert len(segs) == 2
    assert segs[0].speaker_source != "multi_voice"
    assert segs[1].speaker_id == "SPEAKER_01"


def test_resort_multi_voice_without_turns_still_resorted(db, monkeypatch):
    """multi_voice больше не пропускается: даже без turns фразы
    проверяются по эмбеддингам (как обычные строки)."""
    _script_embeddings(monkeypatch, {(1.0, 3.0): [1.0, 0.0],
                                     (4.0, 6.0): [0.0, 1.0]})
    ids = _mk_job(204, [(0.0, 6.0, [_part(1.0, 3.0, "a"), _part(4.0, 6.0, "b")],
                         "SPEAKER_00")])
    _set_source(204, ids[0], "multi_voice")
    n = _resort(204, {"SPEAKER_00": [1.0, 0.0]})
    assert n == 1
    segs = _all_segs(204)
    assert len(segs) == 2
    assert segs[1].speaker_id.startswith("SPEAKER_00-p")


def test_resort_voice_mix_still_skipped(db, monkeypatch):
    _script_embeddings(monkeypatch, {(0.5, 3.9): [1.0, 0.0],
                                     (4.1, 7.0): [0.0, 1.0]})
    ids = _mk_job(205, [(0.0, 8.0, [_mixed_part()], "SPEAKER_00")],
                  turns=TURNS_AB)
    _set_source(205, ids[0], "voice_mix", needs_review=False)
    assert _resort(205, {"SPEAKER_00": [1.0, 0.0],
                         "SPEAKER_01": [0.0, 1.0]}) == 0
    assert len(_all_segs(205)) == 1


# ---- split.py: rebase пословных таймстампов --------------------------------

def test_rebase_child_asr_json_rebases_words(db):
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    from mnema.core.split import _rebase_child_asr_json
    ids = _mk_job(206, [(10.0, 20.0, None, "SPEAKER_00")])
    with get_session() as s:
        seg = s.get(Segment, ids[0])
        seg.asr_json = [{"s": 10.0, "e": 20.0, "t": "a b c",
                         "w": [{"s": 10.0, "e": 14.0, "t": "a"},
                               {"s": 16.0, "e": 20.0, "t": "b"},
                               {"s": 21.0, "e": 24.0, "t": "c"}]}]
        s.commit()
    with get_session() as s:
        _rebase_child_asr_json(s, 206, 12.0, 18.0)
        s.commit()
    with get_session() as s:
        parts = s.get(Segment, ids[0]).asr_json
    assert parts[0]["s"] == 0.0 and parts[0]["e"] == 6.0
    assert parts[0]["w"] == [{"s": 0.0, "e": 2.0, "t": "a"},
                             {"s": 4.0, "e": 6.0, "t": "b"}]


def test_rebase_child_asr_json_drops_empty_words(db):
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    from mnema.core.split import _rebase_child_asr_json
    ids = _mk_job(207, [(10.0, 20.0, None, "SPEAKER_00")])
    with get_session() as s:
        seg = s.get(Segment, ids[0])
        seg.asr_json = [{"s": 10.0, "e": 16.0, "t": "a",
                         "w": [{"s": 21.0, "e": 24.0, "t": "daleko"}]}]
        s.commit()
    with get_session() as s:
        _rebase_child_asr_json(s, 207, 12.0, 18.0)
        s.commit()
    with get_session() as s:
        parts = s.get(Segment, ids[0]).asr_json
    assert parts[0]["s"] == 0.0 and parts[0]["e"] == 4.0
    assert "w" not in parts[0]


# ---- итоговый протокол: перебивающий голос отдельной репликой ----------------

def test_protocol_markdown_marks_interrupting_voice_separately():
    """Финальный транскрипт протокола: смена голоса внутри одной ASR-фразы даёт
    отдельные реплики с разными говорящими, а не одну фразу доминанте."""
    from mnema.core.protocol_md import render_markdown
    job = SimpleNamespace(topic="T", diar_turns=TURNS_AB)
    md = render_markdown(job, {"date": ""}, [_line_with_words()])
    lines = [x for x in md.splitlines() if x.startswith("`")]
    assert len(lines) == 2
    assert "Голос SPEAKER_00" in lines[0]
    assert "moya fraza" in lines[0]
    assert "Голос SPEAKER_01" in lines[1]
    assert "chuzhaya tozhe" in lines[1]


def test_resort_keeps_two_unknown_interrupting_voices_apart(db, monkeypatch):
    """Два разных нераспознанных голоса внутри одной VAD-строки: резка по
    diar turns даёт B и C, но voiceprint не знает никого из них. Метки
    не должны схлопываться в один синтетический кластер (иначе в
    протоколе это один «голос»)."""
    turns = [[0.0, 4.0, "SPEAKER_00"], [4.0, 6.0, "SPEAKER_01"],
             [6.0, 8.0, "SPEAKER_02"], [8.0, 10.0, "SPEAKER_00"]]
    p = _part(0.5, 9.5, "a b c a",
              [_w(0.5, 3.5, "a"), _w(4.1, 5.9, "b"),
               _w(6.1, 7.9, "c"), _w(8.1, 9.5, "a")])
    _script_embeddings(monkeypatch, {(0.5, 3.5): [1.0, 0.0, 0.0],
                                     (4.1, 5.9): [0.0, 1.0, 0.0],
                                     (6.1, 7.9): [0.0, 0.0, 1.0],
                                     (8.1, 9.5): [1.0, 0.0, 0.0]})
    _mk_job(300, [(0.0, 10.0, [p], "SPEAKER_00")], turns=turns)
    _resort(300, {"SPEAKER_00": [1.0, 0.0, 0.0]})
    segs = _all_segs(300)
    assert [x.text for x in segs] == ["a", "b", "c", "a"]
    assert len({x.speaker_id for x in segs}) == 3
    assert segs[1].speaker_id != segs[2].speaker_id


def test_protocol_keeps_two_unknown_interrupting_voices_apart(db, monkeypatch):
    turns = [[0.0, 4.0, "SPEAKER_00"], [4.0, 6.0, "SPEAKER_01"],
             [6.0, 8.0, "SPEAKER_02"], [8.0, 10.0, "SPEAKER_00"]]
    p = _part(0.5, 9.5, "a b c a",
              [_w(0.5, 3.5, "a"), _w(4.1, 5.9, "b"),
               _w(6.1, 7.9, "c"), _w(8.1, 9.5, "a")])
    _script_embeddings(monkeypatch, {(0.5, 3.5): [1.0, 0.0, 0.0],
                                     (4.1, 5.9): [0.0, 1.0, 0.0],
                                     (6.1, 7.9): [0.0, 0.0, 1.0],
                                     (8.1, 9.5): [1.0, 0.0, 0.0]})
    _mk_job(301, [(0.0, 10.0, [p], "SPEAKER_00")], turns=turns)
    _resort(301, {"SPEAKER_00": [1.0, 0.0, 0.0]})
    from mnema.core.protocol_md import render_markdown
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job_turns = s.get(Job, 301).diar_turns
    job = SimpleNamespace(topic="T", diar_turns=job_turns)
    md = render_markdown(job, {"date": ""}, _all_segs(301))
    lines = [x for x in md.splitlines() if x.startswith("`")]
    assert len(lines) == 4
    speakers = [x.split("**")[1] for x in lines]
    assert len(set(speakers)) == 3
    assert speakers[1] != speakers[2]


def test_split_zero_duration_word_inherits_neighbor_voice():
    """Пунктуационные/empty-токены с нулевой длительностью не имеют
    coverage и не должны становиться отдельной репликой base-голоса."""
    from mnema.core.coalesce import split_parts_by_turns
    from mnema.core.diarize import TurnTimeline
    turns = [[0.0, 4.0, "SPEAKER_00"], [4.0, 8.0, "SPEAKER_01"]]
    p = _part(0.5, 7.5, "a x b y",
              [_w(0.5, 1.0, "a"), _w(1.1, 1.1, "x"),
               _w(4.2, 4.5, "b"), _w(4.6, 4.6, "y")])
    out = split_parts_by_turns([p], TurnTimeline(turns), 0.35)
    assert [x["t"] for x in out] == ["a x", "b y"]
    assert [x["s"] for x in out] == [0.5, 4.2]
