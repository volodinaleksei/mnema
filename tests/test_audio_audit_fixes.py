"""Тесты раунда аудита конвейера распознавания/разделения (12.2026).

Движок ASR строки (A1): row.engine обязан отражать ФАКТИЧЕСКИЙ движок
чанка, а не глобальный ASR_ENGINE; распознаваемая речь вне VAD-окон
терялась молча — теперь событие asr_unassigned (B.../dropped).
Устаревшая ветка при пересозданных сегментах уходит молча вместо failed
(A2). Подтверждённая автозаявка открывается обратно, когда перематчинг
больше не подтверждает кластер (C1). Пороги/таймауты читаются устойчиво
(B2). Кэш матчинга на кластер в phrase_resort (B3), tie-break размерности
в mean_embedding (C3), стадия voiceprint при diar_failed — skipped (C5).
"""
import datetime as dt
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, StaticPool


@pytest.fixture()
def env(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    yield tmp_path
    set_engine_for_test(None)


def _mk_job(job_id: int = 1, status: str = "processing") -> int:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        s.add(Job(id=job_id, topic="T", status=status, source="upload",
                  start_at=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)))
        s.commit()
    return job_id


def _make_wav(path: Path, seconds: float, rate: int = 8000) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(rate * seconds))


def _job_wav(env: Path, job_id: int = 1, seconds: float = 1.0) -> Path:
    d = env / "jobs" / str(job_id)
    d.mkdir(parents=True, exist_ok=True)
    wav = d / "meeting.wav"
    _make_wav(wav, seconds)
    return wav


# ---- engine строки (A1) --------------------------------------------------------

def test_map_verbose_joins_engines_of_both_parts():
    from mnema.core.asr_client import _map_verbose_to_segments
    vad = [{"t_start": 0.0, "t_end": 2.0}, {"t_start": 5.0, "t_end": 7.0}]
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 1.0, "text": "raz", "engine": "gigastt"},
        {"start": 1.0, "end": 2.0, "text": "dva", "engine": "faster-whisper"}]}
    out = _map_verbose_to_segments(payload, vad)
    assert out[0]["text"] == "raz dva"
    assert out[0]["engine"] == "faster-whisper+gigastt"
    assert out[1]["engine"] is None
    assert out[1]["text"] == ""


def test_map_verbose_engine_absent_is_none():
    from mnema.core.asr_client import _map_verbose_to_segments
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 1.0, "text": "bez dvizhka"}]}
    out = _map_verbose_to_segments(payload, [{"t_start": 0.0, "t_end": 2.0}])
    assert out[0]["engine"] is None


def test_map_verbose_collects_dropped_starts():
    from mnema.core.asr_client import _map_verbose_to_segments
    vad = [{"t_start": 0.0, "t_end": 2.0}]
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 1.0, "text": "vidno"},
        {"start": 999.0, "end": 999.9, "text": "minio"}]}
    dropped: list[float] = []
    out = _map_verbose_to_segments(payload, vad, dropped)
    assert out[0]["text"] == "vidno"
    assert dropped == [999.0]


def test_map_verbose_dropped_optional_ignores_stray():
    """Без собранного dropped сегмент вне окон просто не попадает ни в
    одну строку (сигнал включается вызывающим явно)."""
    from mnema.core.asr_client import _map_verbose_to_segments
    payload = {"language": "ru", "segments": [
        {"start": 999.0, "end": 999.9, "text": "minio"}]}
    out = _map_verbose_to_segments(payload, [{"t_start": 0.0, "t_end": 2.0}])
    assert out[0]["text"] == ""


def test_owner_vad_unsorted_windows_keep_original_index():
    """Окна VAD могут прийти не по порядку: индекс возврата — исходный,
    а бисекция работает по отсортированному порядку (окна дизъюнктны)."""
    from mnema.core.asr_client import _owner_vad
    vad = [{"t_start": 5.0, "t_end": 7.0}, {"t_start": 0.0, "t_end": 2.0}]
    order = sorted(range(len(vad)), key=lambda i: vad[i]["t_start"])
    starts = [float(vad[i]["t_start"]) for i in order]
    ends = [float(vad[i]["t_end"]) for i in order]
    assert _owner_vad(0.5, 1.0, starts, ends, order) == 1
    assert _owner_vad(6.0, 6.5, starts, ends, order) == 0
    assert _owner_vad(3.0, 4.0, starts, ends, order) is None


# ---- ветка ASR: engine строк и потерянная речь ---------------------------------

def test_run_asr_text_writes_per_row_engine(env, monkeypatch):
    jid = _mk_job(1)
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    _job_wav(env, 1)
    with get_session() as s:
        s.add(Segment(job_id=1, t_start=0.0, t_end=1.0, text="?"))
        s.add(Segment(job_id=1, t_start=2.0, t_end=3.0, text="?"))
        s.commit()
    import mnema.core.asr_client as ac
    from mnema.worker import tasks

    def fake(wav, vad, degraded, dropped):
        return [{"text": "odna", "lang": "ru", "confidence": None,
                 "engine": "faster-whisper"},
                {"text": "dve", "lang": "ru", "confidence": None}]

    monkeypatch.setattr(ac, "transcribe_segments", fake)
    tasks.run_asr_text(1)
    with get_session() as s:
        segs = s.scalars(select(Segment).where(Segment.job_id == 1)
                         .order_by(Segment.t_start)).all()
        # первой строке — фактический движок чанка, второй — глобальный
        assert segs[0].engine == "faster-whisper"
        assert segs[1].engine == ac.engine_name()


def test_run_asr_text_logs_unassigned_speech(env, monkeypatch):
    jid = _mk_job(1)
    from mnema.core.db import get_session
    from mnema.core.models import Segment, SessionEvent
    _job_wav(env, 1)
    with get_session() as s:
        s.add(Segment(job_id=1, t_start=0.0, t_end=1.0, text="?"))
        s.commit()
    import mnema.core.asr_client as ac
    from mnema.worker import tasks

    def fake(wav, vad, degraded, dropped):
        dropped.append(999.0)
        return [{"text": "vidno", "lang": "ru", "confidence": None}]

    monkeypatch.setattr(ac, "transcribe_segments", fake)
    tasks.run_asr_text(1)
    with get_session() as s:
        evs = [(e.event, e.detail) for e in s.query(SessionEvent)
               .filter_by(job_id=1).all()]
    assert any(e[0] == "asr_unassigned" and "999" in (e[1] or "")
               for e in evs)


# ---- ветка speaker: молчаливый выход при пересозданных сегментах (A2) ---------

def test_run_speaker_id_silent_on_segment_change_during_diar(env, monkeypatch):
    jid = _mk_job(1)
    from mnema.core.db import get_session
    import mnema.core.models as m
    wav = _job_wav(env, 1)
    with get_session() as s:
        s.add(m.Segment(job_id=1, t_start=0.2, t_end=2.0, text="y",
                        speaker_source="unresolved"))
        s.commit()

    def fake_diar(w, vad):
        # параллельный rerun prep пересоздал строки во время диаризации
        # (id явный: без AUTOINCREMENT в тестовой БД rowid переиспользовался
        # бы, и гард по id не сработал бы — на реальной БД id не переиспользуется)
        with get_session() as s:
            s.query(m.Segment).filter(m.Segment.job_id == 1).delete()
            s.add(m.Segment(id=5, job_id=1, t_start=0.0, t_end=1.0, text="",
                            speaker_source="unresolved"))
            s.commit()
        return (["A"], [[0.0, 1.0, "A"]], [1.0])

    assert wav.exists()
    monkeypatch.setattr("mnema.core.diarize.diarize_with_turns", fake_diar)
    called = []
    monkeypatch.setattr("mnema.worker.tasks._run_speaker",
                        lambda job_id: called.append(job_id))
    from mnema.worker.tasks import run_speaker_id
    run_speaker_id(1)  # не бросает: живой прогон перезапишет сам
    with get_session() as s:
        assert s.get(m.Job, 1).status == "processing"
        segs = s.scalars(select(m.Segment).where(m.Segment.job_id == 1)).all()
        assert all(seg.speaker_id is None for seg in segs)
        evs = [e.event for e in s.query(m.SessionEvent)
               .filter_by(job_id=1).all()]
        assert "diar_done" not in evs
    assert called == []


# ---- reopen автоподтверждённой заявки (C1) -------------------------------------

def _seg_with_confirmed_request(label: str = "A"):
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    with get_session() as s:
        s.add(Segment(job_id=1, t_start=0.0, t_end=10.0, text="dlino",
                      speaker_source="unresolved"))
        s.add(ReviewRequest(job_id=1, cluster_label=label, status="confirmed",
                            answered_by="voiceprint",
                            answered_ts=dt.datetime.now(dt.timezone.utc)))
        s.commit()
    # сегмент получает метку кластера (как после диаризации)
    with get_session() as s:
        seg = s.scalars(select(Segment).where(Segment.job_id == 1)).first()
        seg.speaker_id = label
        seg.diar_label = label
        s.commit()


def test_rematch_downgrade_reopens_auto_confirmed_request(env, monkeypatch):
    _mk_job(1)
    _seg_with_confirmed_request("A")
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None: None)
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    from mnema.core.speaker_match import run_speaker
    run_speaker(1)
    with get_session() as s:
        rv = s.scalars(select(ReviewRequest)
                       .where(ReviewRequest.job_id == 1)).first()
        assert rv.status == "pending"
        assert rv.answered_by is None and rv.answered_ts is None
        seg = s.scalars(select(Segment).where(Segment.job_id == 1)).first()
        assert seg.speaker_name is None and seg.needs_review


def test_rematch_still_auto_keeps_request_confirmed(env, monkeypatch):
    _mk_job(1)
    _seg_with_confirmed_request("A")
    monkeypatch.setattr("mnema.core.speaker_match.cluster_embedding",
                        lambda wav, segs, turns=None: [1.0, 0.0])
    prof = SimpleNamespace(id=7, employee_name="Ann")
    monkeypatch.setattr("mnema.core.speaker.match_cluster",
                        lambda emb: ("auto", prof, 0.9))
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    from mnema.core.speaker_match import run_speaker
    run_speaker(1)
    with get_session() as s:
        rv = s.scalars(select(ReviewRequest)
                       .where(ReviewRequest.job_id == 1)).first()
        assert rv.status == "confirmed"
        assert rv.answered_by == "voiceprint"
        seg = s.scalars(select(Segment).where(Segment.job_id == 1)).first()
        assert seg.speaker_name == "Ann" and not seg.needs_review


# ---- memo-match на кластер в phrase_resort (B3) --------------------------------

def test_phrase_resort_matches_each_cluster_once(env, monkeypatch):
    jid = _mk_job(1)
    wav = _job_wav(env, 1, 3.0)
    from mnema.core.db import get_session
    import mnema.core.models as m
    with get_session() as s:
        s.add(m.Segment(job_id=1, diar_label="A", speaker_id="A",
                        speaker_name="Ann", speaker_source="voiceprint",
                        needs_review=False, t_start=0.0, t_end=3.0,
                        text="raz dva",
                        asr_json=[{"s": 0.0, "e": 1.0, "t": "raz"},
                                  {"s": 2.0, "e": 3.0, "t": "dva"}]))
        s.commit()
    embs = iter([[1.0, 0.0], [0.0, 1.0]])
    calls: list = []
    monkeypatch.setattr("mnema.core.speaker.compute_embedding_for_file",
                        lambda p: next(embs))

    def fake_match(emb):
        calls.append(emb)
        return ("unresolved", None, 0.0)

    monkeypatch.setattr("mnema.core.speaker.match_cluster", fake_match)
    from mnema.core.speaker_match import phrase_resort
    with get_session() as s:
        segs = s.scalars(select(m.Segment).where(m.Segment.job_id == 1)
                         .order_by(m.Segment.t_start)).all()
        created = phrase_resort(s, 1, wav, list(segs),
                                {"A": [1.0, 0.0]}, set())
    assert created == 1
    # name_for + ensure_review одного нового кластера = ОДИН match_cluster
    assert len(calls) == 1


# ---- mean_embedding: детерминированный tie-break (C3) --------------------------

def test_mean_embedding_tie_keeps_first_dimension():
    from mnema.core.speaker_backfill import mean_embedding
    # обе размерности встречаются по разу — берётся первая встреченная
    assert mean_embedding([[1.0], [2.0, 0.0]]) == [1.0]


# ---- REVIEW_TIMEOUT_HOURS: мусор не роняет ветку (B2) ---------------------------

def test_route_awaiting_review_garbage_hours_uses_default(env, monkeypatch):
    jid = _mk_job(1)
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest
    with get_session() as s:
        s.add(ReviewRequest(job_id=1, cluster_label="A", status="pending"))
        s.commit()
    monkeypatch.setenv("REVIEW_TIMEOUT_HOURS", "ne-chislo")
    from mnema.worker.tasks import _route_awaiting_review_if_unresolved
    assert _route_awaiting_review_if_unresolved(jid) is True
    with get_session() as s:
        job = s.get(Job, 1)
        assert job.status == "awaiting_review"
        # дефолт 48 ч (мусорное значение не подняло ValueError); DateTime в
        # SQLite отдаёт наивный UTC — сравниваем с наивным now
        naive_now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        delta = job.review_deadline - naive_now
        assert dt.timedelta(hours=47) < delta < dt.timedelta(hours=49)


# ---- стадия voiceprint при diar_failed — skipped (C5) ---------------------------

def test_stage_voiceprint_skipped_when_diar_failed(env):
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    jid = _mk_job(1, status="awaiting_review")
    with get_session() as s:
        s.add(SessionEvent(job_id=jid, event="vad_done"))
        s.add(SessionEvent(job_id=jid, event="asr_done"))
        s.add(SessionEvent(job_id=jid, event="diar_done"))
        s.add(SessionEvent(job_id=jid, event="diar_failed"))
        s.commit()
    from mnema.core.stages import build_stages
    states = {st["key"]: st["state"] for st in build_stages(jid)}
    assert states["voiceprint"] == "skipped"
    assert states["speaker"] == "done"


# ---- аудит e70712f: пустой текст не речь и не движок ---------------------------

def test_map_verbose_empty_text_not_counted_or_engine_tagged():
    from mnema.core.asr_client import _map_verbose_to_segments
    vad = [{"t_start": 0.0, "t_end": 2.0}]
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 1.0, "text": "slovo", "engine": "gigastt"},
        {"start": 1.0, "end": 2.0, "text": " ", "engine": "faster-whisper"},
        {"start": 999.0, "end": 999.5, "text": "", "engine": "gigastt"}]}
    dropped: list[float] = []
    out = _map_verbose_to_segments(payload, vad, dropped)
    assert out[0]["text"] == "slovo"
    assert out[0]["engine"] == "gigastt"
    assert dropped == []


def test_map_verbose_empty_text_logprob_does_not_lower_confidence():
    import math
    from mnema.core.asr_client import _map_verbose_to_segments
    vad = [{"t_start": 0.0, "t_end": 2.0}]
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 1.0, "text": "slovo", "avg_logprob": -0.1},
        {"start": 1.0, "end": 2.0, "text": " ", "avg_logprob": -3.0}]}
    out = _map_verbose_to_segments(payload, vad)
    assert out[0]["confidence"] == pytest.approx(math.exp(-0.1))


def test_map_verbose_non_string_text_is_ignored():
    from mnema.core.asr_client import _map_verbose_to_segments
    vad = [{"t_start": 0.0, "t_end": 2.0}]
    payload = {"language": "ru", "segments": [
        {"start": 0.0, "end": 1.0, "text": 123, "engine": "gigastt"},
        {"start": 999.0, "end": 999.5, "text": {"bad": True}}]}
    dropped: list[float] = []
    out = _map_verbose_to_segments(payload, vad, dropped)
    assert out[0]["text"] == ""
    assert out[0]["engine"] is None
    assert dropped == []


# ---- аудит e70712f: гард сравнивает (id, t_start, t_end), не только id ---------

def test_run_asr_text_guard_compares_window_times(env, monkeypatch):
    """SQLite переиспользует rowid segments: rerun prep может выдать те же id
    с другими границами окна — гард обязан такое ловить."""
    _mk_job(1)
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    _job_wav(env, 1)
    with get_session() as s:
        s.add(Segment(id=1, job_id=1, t_start=0.0, t_end=1.0, text="?"))
        s.add(Segment(id=2, job_id=1, t_start=2.0, t_end=3.0, text="?"))
        s.commit()
    import mnema.core.asr_client as ac
    from mnema.worker import tasks

    def fake(wav, vad, degraded, dropped):
        # те же id, но окна другие (rerun пересоздал строки, rowid совпали)
        with get_session() as s:
            rows = s.scalars(select(Segment).where(Segment.job_id == 1)
                             .order_by(Segment.t_start)).all()
            rows[0].t_end = 9.0
            rows[1].t_start = 10.0
            s.commit()
        return [{"text": "odna", "lang": "ru", "confidence": None},
                {"text": "dve", "lang": "ru", "confidence": None}]

    monkeypatch.setattr(ac, "transcribe_segments", fake)
    tasks.run_asr_text(1)
    with get_session() as s:
        assert s.get(Job, 1).status == "processing"
        segs = s.scalars(select(Segment).where(Segment.job_id == 1)).all()
        assert all(seg.text == "?" for seg in segs)


def test_run_asr_text_empty_stale_result_does_not_fail_live_job(env, monkeypatch):
    """Пустой результат устаревшей ветки при пересозданных сегментах не
    должен валить живой rerun: _ensure_asr_text проверяется ПОСЛЕ гарда."""
    _mk_job(1)
    from mnema.core.db import get_session
    from mnema.core.models import Job, Segment
    _job_wav(env, 1)
    with get_session() as s:
        s.add(Segment(id=1, job_id=1, t_start=0.0, t_end=1.0, text="?"))
        s.commit()
    import mnema.core.asr_client as ac
    from mnema.worker import tasks

    def fake(wav, vad, degraded, dropped):
        with get_session() as s:
            seg = s.get(Segment, 1)
            seg.t_end = 7.0
            s.commit()
        return [{"text": "", "lang": "ru", "confidence": None}]

    monkeypatch.setattr(ac, "transcribe_segments", fake)
    tasks.run_asr_text(1)  # не бросает
    with get_session() as s:
        assert s.get(Job, 1).status == "processing"
        assert s.get(Segment, 1).text == "?"


def test_run_speaker_id_guard_compares_window_times(env, monkeypatch):
    _mk_job(1)
    from mnema.core.db import get_session
    import mnema.core.models as m
    _job_wav(env, 1)
    with get_session() as s:
        s.add(m.Segment(id=3, job_id=1, t_start=0.2, t_end=2.0, text="y",
                        speaker_source="unresolved"))
        s.commit()

    def fake_diar(w, vad):
        # те же id, другие границы окна
        with get_session() as s:
            seg = s.get(m.Segment, 3)
            seg.t_end = 8.0
            s.commit()
        return (["A"], [[0.0, 9.0, "A"]], [1.0])

    monkeypatch.setattr("mnema.core.diarize.diarize_with_turns", fake_diar)
    called = []
    monkeypatch.setattr("mnema.worker.tasks._run_speaker",
                        lambda job_id: called.append(job_id))
    from mnema.worker.tasks import run_speaker_id
    run_speaker_id(1)
    with get_session() as s:
        assert s.get(m.Job, 1).status == "processing"
        seg = s.get(m.Segment, 3)
        assert seg.speaker_id is None
        evs = [e.event for e in s.query(m.SessionEvent)
               .filter_by(job_id=1).all()]
        assert "diar_done" not in evs
    assert called == []
