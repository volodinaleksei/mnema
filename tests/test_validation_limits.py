"""P2-1: ограничения длины строковых колонок на входах.

SQLite не проверяет ``VARCHAR(n)``, PostgreSQL — проверяет и падал
``DataError``/500 на длинной теме/заметке/имени. Проверяем, что значения
успешно сохраняются обрезанными по реальным длинам колонок.
"""
import logging
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-limits")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-limits")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-limits.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


# ---- helper ---------------------------------------------------------------
def test_limits_match_model_columns():
    """Константы в validation.py не должны разойтись с models.py."""
    from mnema.core import models, validation
    assert validation.JOB_TOPIC_MAX == models.Job.__table__.c.topic.type.length
    assert validation.JOB_NOTE_MAX == models.Job.__table__.c.note.type.length
    assert (validation.PRESET_TITLE_MAX
            == models.PresetLink.__table__.c.title.type.length)
    assert (validation.SPEAKER_NAME_MAX
            == models.Segment.__table__.c.speaker_name.type.length)
    assert (validation.EMPLOYEE_NAME_MAX
            == models.VoiceProfile.__table__.c.employee_name.type.length)
    assert (validation.EMPLOYEE_ID_MAX
            == models.VoiceProfile.__table__.c.employee_id.type.length)
    assert (validation.POSITION_MAX
            == models.VoiceProfile.__table__.c.position.type.length)
    assert (validation.EVENT_NAME_MAX
            == models.SessionEvent.__table__.c.event.type.length)


def test_clip_str_keeps_none_and_short_values():
    from mnema.core.validation import clip_str
    assert clip_str(None, 5, field="f") is None
    assert clip_str("", 5, field="f") == ""
    assert clip_str("abc", 5, field="f") == "abc"


def test_clip_str_truncates_and_logs(caplog):
    from mnema.core.validation import clip_str
    with caplog.at_level(logging.WARNING, logger="mnema.validation"):
        out = clip_str("abcdef", 3, field="job.topic")
    assert out == "abc"
    assert "job.topic" in caplog.text


# ---- Job.topic ------------------------------------------------------------
def test_create_job_clips_long_topic(client):
    topic = "Т" * 600
    r = client.post("/api/jobs", json={"meeting_id": "111222331",
                                       "topic": topic})
    assert r.status_code == 200
    data = client.get(f"/api/jobs/{r.json()['id']}").json()
    assert len(data["topic"]) == 512
    assert data["topic"] == topic[:512]


def test_rename_job_clips_long_topic(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222332"}).json()["id"]
    r = client.post(f"/jobs/{jid}/rename",
                    data={"topic": "R" * 600})
    assert r.status_code == 200
    assert len(r.json()["topic"]) == 512
    assert len(client.get(f"/api/jobs/{jid}").json()["topic"]) == 512


# ---- Job.note -------------------------------------------------------------
def test_upload_clips_long_topic_and_note(client):
    r = client.post("/api/uploads", json={
        "filename": "a.mp3", "bytes_total": 100,
        "topic": "U" * 600, "note": "N" * 300})
    assert r.status_code == 200
    data = client.get(f"/api/jobs/{r.json()['job_id']}").json()
    assert len(data["topic"]) == 512
    assert len(data["note"]) == 255
    assert data["note"] == "N" * 255


# ---- PresetLink.title -----------------------------------------------------
def test_add_preset_clips_long_title(client):
    r = client.post("/presets/add", data={
        "title": "P" * 400,
        "meeting_link": "https://us06web.zoom.us/j/123456789"},
        follow_redirects=False)
    assert r.status_code == 303
    from mnema.core.presets_api import list_presets
    presets = list_presets()
    assert len(presets) == 1
    assert len(presets[0].title) == 255


# ---- VoiceProfile.employee_name / POSITION / employee_id -------------------
def test_create_profile_clips_long_name(client):
    r = client.post("/api/voice-profiles", json={
        "employee_name": "V" * 400, "employee_id": "E" * 100,
        "position": "D" * 300, "consent": True})
    assert r.status_code == 200
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        v = s.get(VoiceProfile, r.json()["id"])
        assert len(v.employee_name) == 255
        assert len(v.employee_id) == 64
        assert len(v.position) == 255


def test_create_profile_rejects_blank_name(client):
    r = client.post("/api/voice-profiles", json={
        "employee_name": "   ", "consent": True})
    assert r.status_code == 400


def test_patch_profile_clips_long_name(client):
    r = client.post("/api/voice-profiles", json={"employee_name": "Ivanov",
                                                 "consent": True})
    vid = r.json()["id"]
    r = client.patch(f"/api/voice-profiles/{vid}",
                     json={"employee_name": "P" * 400})
    assert r.status_code == 200
    assert len(r.json()["employee_name"]) == 255
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    with get_session() as s:
        assert len(s.get(VoiceProfile, vid).employee_name) == 255


# ---- Segment.speaker_name (правка имён в протоколе) -----------------------
def test_protocol_segment_name_clipped(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222333"}).json()["id"]
    from mnema.core.db import get_session
    from mnema.core.models import Protocol, Segment
    with get_session() as s:
        p = Protocol(job_id=jid)  # без md_path: refresh_protocol — no-op
        s.add(p)
        s.flush()
        seg = Segment(job_id=jid, t_start=0.0, t_end=1.0, text="x")
        s.add(seg)
        s.commit()
        pid, sid = p.id, seg.id
    r = client.patch(f"/api/protocols/{pid}/segments",
                     json={"segments": [{"id": sid,
                                         "speaker_name": "S" * 400}]})
    assert r.status_code == 200
    with get_session() as s:
        name = s.get(Segment, sid).speaker_name
    assert len(name) == 255
    assert name == "S" * 255


# ---- SessionEvent.event / detail (POST /api/jobs/{id}/events) --------------
def _events_for(jid, event):
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        return s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid,
            SessionEvent.event == event)).all()


def test_job_event_clips_long_detail(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222340"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/events",
                    json={"event": "joined", "detail": "D" * 5000})
    assert r.status_code == 200
    evs = _events_for(jid, "joined")
    assert len(evs) == 1
    assert evs[0].detail == "D" * 1000
    card = client.get(f"/api/jobs/{jid}").json()["events"]
    joined = [e for e in card if e["event"] == "joined"]
    assert joined and len(joined[0]["detail"]) == 1000


def test_job_event_clips_long_event_name(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222341"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/events",
                    json={"event": "E" * 200, "detail": "x"})
    assert r.status_code == 200
    evs = _events_for(jid, "E" * 64)
    assert len(evs) == 1
    assert evs[0].event == "E" * 64


def test_job_event_rejects_blank_event(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222342"}).json()["id"]
    from sqlalchemy import func, select
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        before = s.scalar(select(func.count()).select_from(SessionEvent)
                          .where(SessionEvent.job_id == jid))
    for bad in ("", "   "):
        r = client.post(f"/api/jobs/{jid}/events",
                        json={"event": bad, "detail": "x"})
        assert r.status_code == 400
    with get_session() as s:
        after = s.scalar(select(func.count()).select_from(SessionEvent)
                          .where(SessionEvent.job_id == jid))
    assert after == before


def test_job_event_keeps_normal_event_intact(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222343"}).json()["id"]
    assert client.post(f"/api/jobs/{jid}/events",
                       json={"event": "joined", "detail": "ok"}).status_code == 200
    assert client.post(f"/api/jobs/{jid}/events",
                       json={"event": "left"}).status_code == 200
    assert _events_for(jid, "joined")[0].detail == "ok"
    assert _events_for(jid, "left")[0].detail is None


# ---- аудит 12.2026: новые клипы полей --------------------------------------

def test_status_clips_fail_reason_to_column_64(client):
    """fail_reason уходит в String(64): без клипа длинное значение web-bot
    давало DataError/500 прямо в переходе в failed (Postgres)."""
    jid = client.post("/api/jobs", json={"meeting_id": "111222360"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/status",
                    json={"status": "failed", "fail_reason": "F" * 200,
                          "error": "E" * 5000})
    assert r.status_code == 200
    card = client.get(f"/api/jobs/{jid}").json()
    assert card["fail_reason"] == "F" * 64
    assert len(card["error"]) == 1000


def test_alert_clips_dedup_key_to_255(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222361"}).json()["id"]
    r = client.post("/api/alert",
                    json={"job_id": jid, "subject": "s", "body": "b",
                          "dedup_key": "K" * 400})
    assert r.status_code == 200
    from mnema.core.db import get_session
    from mnema.core.models import Notification
    with get_session() as s:
        n = s.get(Notification, r.json()["queued"])
        assert n is not None
        assert len(n.dedup_key) == 255


def test_review_answer_ignores_client_supplied_answered_by(client):
    """Аудит 12.2026: answered_by больше не берётся из тела запроса (подделать
    нельзя) — только из личности запроса; в открытом режиме это «operator»."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest
    with get_session() as s:
        j = Job(topic="rv", status="awaiting_review")
        s.add(j)
        s.flush()
        rv = ReviewRequest(job_id=j.id, cluster_label="SPEAKER_00")
        s.add(rv)
        s.commit()
        rid = rv.id
    r = client.post(f"/api/reviews/{rid}",
                    json={"employee_name": "Ivanov I.I.", "create_new": False,
                          "answered_by": "W" * 200})
    assert r.status_code == 200
    with get_session() as s:
        assert s.get(ReviewRequest, rid).answered_by == "operator"


def test_job_in_rejects_oversize_pwd(client):
    r = client.post("/api/jobs", json={"meeting_id": "111222362",
                                       "pwd": "П" * 1025})
    assert r.status_code == 422


def test_cancel_race_gives_409_not_500(client, monkeypatch):
    """Гонка: status изменился между чтением и transition внутри cancel_job —
    ValueError из перехода конвертируется в 409, а не 500."""
    jid = client.post("/api/jobs",
                      json={"meeting_id": "111222363"}).json()["id"]
    # cancel_job -> pipeline.transition импортируется локально из .pipeline —
    # патчим атрибут модуля pipeline (локальный import возьмёт его по имени)
    import mnema.core.pipeline as pl
    monkeypatch.setattr(pl, "transition",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    r = client.delete(f"/api/jobs/{jid}")
    assert r.status_code == 409


def test_confirm_end_event_detail_clipped(client):
    """reason клипнется в 255 (запрос/колонка) — в SessionEvent должен попасть
    ТОТ же обрезанный текст, а не сырой body.reason."""
    jid = client.post("/api/jobs", json={"meeting_id": "111222364"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    r = client.post(f"/api/jobs/{jid}/confirm-end",
                    json={"reason": "R" * 600})
    assert r.status_code == 200
    evs = _events_for(jid, "confirm_end_requested")
    assert len(evs) == 1
    assert evs[0].detail == "R" * 255
