"""Testy web-interfeysa: bokovoe menю, aktivnye punkty, schetchiki, pustye sostoyaniya.

Pravila v testah te zhe, chto i v test_api_integration: in-memory SQLite + StaticPool,
redis nedostupen (enqueue — no-op), TestClient podnimaet lifespan api.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-ui.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # zavedomo niet
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def web(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # registraciya tablits
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _mk_job(status="scheduled", topic="T", zoom_meeting_id=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic=topic, status=status, zoom_meeting_id=zoom_meeting_id,
                start_at=dt.datetime.now(dt.timezone.utc))
        s.add(j)
        s.commit()
        return j.id


def _mk_review(job_id, status="pending"):
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    with get_session() as s:
        s.add(ReviewRequest(job_id=job_id, cluster_label="SPEAKER_00", status=status))
        s.commit()


def test_sidebar_marks_current_section(web):
    """Na kazhdoy stranitse rovno odin aktivnyy punkt — i tot, chto otkryt."""
    cases = [
        ("/", 'href="/" class="active" aria-current="page">Панель управления'),
        ("/jobs", 'href="/jobs" class="active" aria-current="page">Встречи'),
        ("/protocols", 'href="/protocols" class="active" aria-current="page">Протоколы'),
        ("/reviews", 'href="/reviews" class="active" aria-current="page">Уточнения'),
        ("/voices", 'href="/voices" class="active" aria-current="page">Реестр голосов'),
    ]
    for path, expected in cases:
        html = web.get(path).text
        assert expected in html, path
        assert html.count('aria-current="page"') == 1, path


def test_sidebar_review_counter_counts_only_pending(web):
    jid = _mk_job()
    _mk_review(jid)
    _mk_review(jid)
    _mk_review(jid, status="answered")
    html = web.get("/").text
    assert 'title="Ожидают уточнения">2</span>' in html


def test_sidebar_hides_review_counter_without_pending(web):
    assert 'title="Ожидают уточнения"' not in web.get("/").text


def test_sidebar_active_recording_badge(web):
    _mk_job(status="recording")
    _mk_job(status="launching")
    _mk_job(status="scheduled")
    _mk_job(status="done")
    html = web.get("/").text
    assert 'title="Активная запись">2</span>' in html


def test_sidebar_counts_helper_returns_dict(web):
    from mnema.api.main import _sidebar_counts
    jid = _mk_job(status="recording")
    _mk_review(jid)
    assert _sidebar_counts() == {"reviews": 1, "active": 1}


def test_sidebar_counts_helper_survives_db_error(monkeypatch):
    from mnema.api import main as api_main

    def boom(*_a, **_kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(api_main, "get_session", boom)
    assert api_main._sidebar_counts() == {"reviews": 0, "active": 0}


def test_job_detail_has_breadcrumbs_and_em_dash_for_missing_zoom_id(web):
    jid = _mk_job(topic="Планёрка")
    html = web.get(f"/jobs/{jid}").text
    assert 'class="crumbs"' in html
    assert 'href="/jobs">Встречи</a>' in html
    assert "<th>Встреча Zoom</th><td>—</td>" in html


def test_empty_states_on_lists(web):
    assert "Встреч пока нет" in web.get("/jobs").text
    assert "Протоколов пока нет" in web.get("/protocols").text
    assert "Уточнений нет" in web.get("/reviews").text
    assert "Профилей пока нет" in web.get("/voices").text
    assert "Активных записей нет" in web.get("/").text
