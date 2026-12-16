"""P2-9: import .ics не должен создавать встречи по CANCEL/STATUS:CANCELLED.

CANCEL-событие отменяет ранее импортированную по тому же UID встречу — той же
политикой, что mail-sync (`_apply_event`): только created_by=ics, только из
отменяемых статусов, переход через `cancel_job` (ALLOWED_TRANSITIONS).
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine, select

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-ics-cancel")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-ics-cancel")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-ics-cancel.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ.setdefault("APP_TZ", "Europe/Moscow")


@pytest.fixture()
def db(tmp_path, monkeypatch):
    import mnema.core.models  # noqa: F401 — модели ДО create_all
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    # постановка в очередь — вне предмета теста (redis в тестах недоступен)
    monkeypatch.setattr("mnema.core.scheduler.schedule_job_for",
                        lambda jid: None)
    return engine


def _ics(uid: str, *, method: str = "REQUEST",
         status: str | None = None,
         start: str | None = "20300113T140000Z",
         end: str | None = "20300113T150000Z",
         link: str | None = "https://zoom.us/j/1234567890",
         summary: str = "Планёрка") -> str:
    """Собрать VCALENDAR; link=None/start=None — CANCEL-письмо без данных."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"METHOD:{method}",
             "BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{summary}"]
    if start is not None:
        lines.append(f"DTSTART:{start}")
    if end is not None:
        lines.append(f"DTEND:{end}")
    if status is not None:
        lines.append(f"STATUS:{status}")
    if link is not None:
        lines.append(f"DESCRIPTION:Join: {link}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def _jobs():
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        return list(s.scalars(select(Job).order_by(Job.id)).all())


def test_import_request_creates_job(db):
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("req-1@host")) == 1
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0].status == "scheduled"
    assert jobs[0].created_by == "ics"


def test_import_request_uses_planned_end_not_hard_duration_limit(db):
    """DTEND календаря — мягкий плановый конец (встреча может переработать),
    а не жёсткий duration_max_min, который обрывает запись ровно в DTEND."""
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("req-end@host")) == 1
    job = _jobs()[0]
    assert job.end_at.replace(tzinfo=dt.timezone.utc) == dt.datetime(
        2030, 1, 13, 15, 0, tzinfo=dt.timezone.utc)
    assert job.duration_max_min is None


def test_import_request_with_zero_duration_imports_without_end(db):
    """DTEND == DTSTART — вырожденная длительность: встреча импортируется,
    но планового конца нет (раньше create_job бросал ValueError и событие
    пропускалось)."""
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("req-zero@host",
                           end="20300113T140000Z")) == 1
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0].end_at is None
    assert jobs[0].duration_max_min is None


def test_import_request_with_negative_duration_imports_without_end(db):
    """DTEND < DTSTART — тоже без планового конца, событие не теряется."""
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("req-neg@host",
                           end="20300113T130000Z")) == 1
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0].end_at is None
    assert jobs[0].duration_max_min is None


def test_import_cancel_without_link_creates_nothing(db):
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("cancel-1@host", method="CANCEL",
                           start=None, end=None, link=None)) == 0
    assert _jobs() == []


def test_import_status_cancelled_creates_nothing(db):
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("cancel-2@host", status="CANCELLED")) == 0
    assert _jobs() == []


def test_import_cancel_cancels_existing_job_by_uid(db):
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("meet-1@host")) == 1
    before = _jobs()
    assert len(before) == 1
    assert import_ics(_ics("meet-1@host", method="CANCEL",
                           start=None, end=None, link=None)) == 0
    jobs = _jobs()
    assert len(jobs) == 1  # дубликат не создан
    assert jobs[0].id == before[0].id
    assert jobs[0].status == "cancelled"


def test_import_cancel_records_session_event(db):
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("meet-2@host")) == 1
    jid = _jobs()[0].id
    assert import_ics(_ics("meet-2@host", method="CANCEL",
                           start=None, end=None, link=None)) == 0
    with get_session() as s:
        events = [e.event for e in s.scalars(
            select(SessionEvent).where(SessionEvent.job_id == jid))]
    assert "ics_cancelled" in events


def test_import_cancel_through_preparsed_events(db):
    """Роут /jobs/import-ics передаёт уже разобранные события с
    require_link=False — CANCEL без ссылки доходит до import_ics."""
    from mnema.core.scheduler import import_ics, parse_ics
    assert import_ics(_ics("meet-3@host")) == 1
    cancel_text = _ics("meet-3@host", method="CANCEL",
                       start=None, end=None, link=None)
    assert import_ics(cancel_text,
                      parse_ics(cancel_text, require_link=False)) == 0
    assert _jobs()[0].status == "cancelled"


@pytest.mark.parametrize("status", ["processing", "done", "failed"])
def test_import_cancel_leaves_non_cancellable_job_alone(db, status):
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("meet-4@host")) == 1
    jid = _jobs()[0].id
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        s.get(Job, jid).status = status
        s.commit()
    assert import_ics(_ics("meet-4@host", method="CANCEL",
                           start=None, end=None, link=None)) == 0
    assert _jobs()[0].status == status


def test_import_cancel_ignores_other_source(db):
    """UID занят встречей другого источника (mail/api) — ics её не отменяет."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        s.add(Job(topic="чужая", status="scheduled", created_by="mail",
                  ics_uid="foreign-1@host"))
        s.commit()
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("foreign-1@host", method="CANCEL",
                           start=None, end=None, link=None)) == 0
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0].status == "scheduled"


def test_import_cancel_unknown_uid_creates_nothing(db):
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("never-seen@host", method="CANCEL",
                           start=None, end=None, link=None)) == 0
    assert _jobs() == []


def test_import_request_after_cancel_is_not_duplicated(db):
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("meet-5@host")) == 1
    assert import_ics(_ics("meet-5@host", method="CANCEL",
                           start=None, end=None, link=None)) == 0
    # повторное приглашение по тому же UID не воскрешает встречу дублем
    assert import_ics(_ics("meet-5@host")) == 0
    assert len(_jobs()) == 1
