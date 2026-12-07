"""Тесты сборки этапов конвейера (mnema.core.stages) для web-интерфейса."""
import datetime as dt

import pytest
from sqlalchemy import create_engine, StaticPool


@pytest.fixture()
def env(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    yield
    set_engine_for_test(None)


def _mk_job(status="processing", source="upload", fail_reason=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = Job(topic="T", status=status, source=source,
                  start_at=dt.datetime(2026, 9, 18, tzinfo=dt.timezone.utc),
                  fail_reason=fail_reason)
        s.add(job)
        s.commit()
        return job.id


def _ev(job_id, event, detail=None):
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        s.add(SessionEvent(job_id=job_id, event=event, detail=detail))
        s.commit()


def _states(stages):
    return {st["key"]: st["state"] for st in stages}


def test_stages_returns_all_defs_in_order(env):
    from mnema.core.stages import STAGE_DEFS, build_stages
    jid = _mk_job(status="scheduled", source="zoom")
    stages = build_stages(jid)
    assert [st["key"] for st in stages] == [k for k, _, _ in STAGE_DEFS]


def test_created_always_done(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="scheduled", source="zoom")
    assert _states(build_stages(jid))["created"] == "done"


def test_upload_skipped_for_zoom_job(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="processing", source="zoom")
    assert _states(build_stages(jid))["upload"] == "skipped"


def test_recording_skipped_for_upload_job(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="processing", source="upload")
    assert _states(build_stages(jid))["recording"] == "skipped"


def test_upload_stage_running_then_done(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="uploading", source="upload")
    assert _states(build_stages(jid))["upload"] == "running"
    _ev(jid, "upload_complete")
    assert _states(build_stages(jid))["upload"] == "done"


def test_full_processing_pipeline_states(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="processing", source="upload")
    for e in ("vad_start", "vad_done", "asr_start", "asr_done",
              "diar_start", "diar_done", "voiceprint_start"):
        _ev(jid, e)
    st = _states(build_stages(jid))
    assert st["prep"] == "done"
    assert st["asr"] == "done"
    assert st["speaker"] == "done"
    assert st["voiceprint"] == "running"


def test_awaiting_llm_marks_llm_running(env):
    from mnema.core.stages import build_stages
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    jid = _mk_job(status="awaiting_llm", source="upload")
    for e in ("vad_done", "asr_done", "diar_done", "voiceprint_done", "llm_start"):
        _ev(jid, e)
    with get_session() as s:
        s.add(Protocol(job_id=jid, json_data={"transcript_only": True},
                       steno_md_path="/tmp/s.md"))
        s.commit()
    st = _states(build_stages(jid))
    assert st["steno"] == "done"
    assert st["llm"] == "running"


def test_llm_invalid_json_failure_marks_llm_failed(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="failed", source="upload", fail_reason="llm_invalid_json")
    for e in ("vad_done", "asr_done", "diar_done", "steno_done", "llm_start"):
        _ev(jid, e)
    _ev(jid, "structure_error", "Server disconnected without sending a response.")
    st = build_stages(jid)
    states = _states(st)
    assert states["llm"] == "failed"
    assert states["asr"] == "done"
    assert states["done"] == "failed"
    llm = next(s for s in st if s["key"] == "llm")
    assert "disconnected" in (llm["detail"] or "")


def test_done_job_all_key_stages_done(env):
    from mnema.core.stages import build_stages
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    jid = _mk_job(status="done", source="zoom")
    for e in ("vad_done", "asr_done", "diar_done", "voiceprint_done", "steno_done",
              "llm_done"):
        _ev(jid, e)
    with get_session() as s:
        s.add(Protocol(job_id=jid, json_data={"summary": "x"}, md_path="/tmp/p.md"))
        s.commit()
    st = _states(build_stages(jid))
    assert st["llm"] == "done"
    assert st["done"] == "done"
    assert st["review"] == "skipped"


def test_awaiting_review_shows_review_running(env):
    from mnema.core.stages import build_stages
    from mnema.core.db import get_session
    from mnema.core.models import Protocol, ReviewRequest
    jid = _mk_job(status="awaiting_review", source="zoom")
    for e in ("vad_done", "asr_done", "diar_done", "llm_done"):
        _ev(jid, e)
    with get_session() as s:
        s.add(Protocol(job_id=jid, json_data={"summary": "x"}, md_path="/tmp/p.md"))
        s.add(ReviewRequest(job_id=jid, cluster_label="S0", status="pending"))
        s.commit()
    st = _states(build_stages(jid))
    assert st["review"] == "running"
    assert st["voiceprint"] == "done"


def test_asr_failure_marks_asr_failed(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="failed", source="upload", fail_reason="asr_error")
    _ev(jid, "vad_done")
    _ev(jid, "asr_start", "engine=stub")
    _ev(jid, "asr_error", "connection refused")
    st = _states(build_stages(jid))
    assert st["asr"] == "failed"
    assert st["prep"] == "done"
    assert st["speaker"] == "pending"


# ---------------------------------------------------------------- этап split
def _prep_done(jid):
    for e in ("vad_done", "asr_done", "diar_done", "voiceprint_done",
              "steno_done"):
        _ev(jid, e)


def test_split_stage_present_between_review_and_llm(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="processing", source="zoom")
    keys = [st["key"] for st in build_stages(jid)]
    assert keys.index("review") < keys.index("split") < keys.index("llm")


def test_split_running_when_steno_done_processing(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="processing", source="upload")
    _prep_done(jid)
    assert _states(build_stages(jid))["split"] == "running"


def test_split_done_by_event(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="processing", source="upload")
    _prep_done(jid)
    _ev(jid, "split_done", "границы: 00:45:00")
    st = build_stages(jid)
    sp = next(s for s in st if s["key"] == "split")
    assert sp["state"] == "done" and sp["ts"] is not None


def test_split_skipped_by_event(env):
    from mnema.core.stages import build_stages
    jid = _mk_job(status="processing", source="upload")
    _prep_done(jid)
    _ev(jid, "split_skipped", "too_short")
    assert _states(build_stages(jid))["split"] == "skipped"


def test_split_skipped_for_old_done_job(env):
    """Старый job (до введения этапа): нет split-событий и split_json, есть done."""
    from mnema.core.stages import build_stages
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    jid = _mk_job(status="done", source="zoom")
    for e in ("vad_done", "asr_done", "diar_done", "voiceprint_done",
              "steno_done", "llm_done"):
        _ev(jid, e)
    with get_session() as s:
        s.add(Protocol(job_id=jid, json_data={"summary": "x"}, md_path="/tmp/p.md"))
        s.commit()
    assert _states(build_stages(jid))["split"] == "skipped"


def test_split_child_hides_upload_and_recording(env):
    from mnema.core.stages import build_stages
    from mnema.core.db import get_session
    from mnema.core.models import Job
    parent = _mk_job(status="processing", source="zoom")
    with get_session() as s:
        child = Job(topic="Часть", status="processing", source="split",
                    parent_job_id=parent)
        s.add(child)
        s.commit()
        cid = child.id
    st = _states(build_stages(cid))
    assert st["upload"] == "skipped"
    assert st["recording"] == "skipped"
    assert st["split"] == "skipped"  # потомок сам не делится


def test_done_stage_title_state_aware(env):
    """«Протокол готов» — только для done; при сбое стадия финализации
    не должна называться «готов» с бейджем «Ошибка» (UI-ремарка 12.2026)."""
    from mnema.core.stages import build_stages
    jid_failed = _mk_job(status="failed", source="zoom",
                         fail_reason="stalled_processing")
    failed = build_stages(jid_failed)[-1]
    assert failed["state"] == "failed"
    assert failed["title"] == "Финализация протокола"
    jid_done = _mk_job(status="done", source="zoom")
    done = build_stages(jid_done)[-1]
    assert done["state"] == "done"
    assert done["title"] == "Протокол готов"
    jid_processing = _mk_job(status="processing", source="zoom")
    pending = build_stages(jid_processing)[-1]
    assert pending["state"] == "pending"
    assert pending["title"] == "Финализация протокола"


def test_failed_stage_maps_new_fail_reasons():
    from mnema.core.stages import _failed_stage
    assert _failed_stage("room_busy", {}) == "recording"
    assert _failed_stage("launch_missed", {}) == "recording"
    assert _failed_stage("wrong_password", {}) == "recording"
    assert _failed_stage("recording_lost", {}) == "recording"
    assert _failed_stage("salvage_error", {}) == "recording"
    assert _failed_stage("speaker_error", {}) == "speaker"
    assert _failed_stage("voiceprint_error", {}) == "voiceprint"
