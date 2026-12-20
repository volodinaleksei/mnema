"""Участники приглашения (ICS ATTENDEE): парсинг и хранение в Job.attendees_json.

Задел для будущей рассылки протоколов: имена, почты и статусы ответа
(PARTSTAT) живых участников (CUTYPE=INDIVIDUAL) должны доходить до БД,
комнаты-ресурсы — нет. Redis в тестах заведомо недоступен (enqueue — no-op).
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp-att")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-att")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-att")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-att.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""
os.environ.setdefault("APP_TZ", "Europe/Moscow")


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401 — регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    yield engine


@pytest.fixture(autouse=True)
def clean_scheduler():
    yield
    from mnema.core import scheduler
    sch = scheduler._scheduler
    if sch is not None:
        try:
            sch.remove_all_jobs()
        except Exception:  # noqa: BLE001
            pass
        if sch.running:
            sch.shutdown(wait=True)
        scheduler._scheduler = None


def _ics(lines: list[str]) -> str:
    body = "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "METHOD:REQUEST",
                        "BEGIN:VEVENT"] + lines +
                       ["END:VEVENT", "END:VCALENDAR"])
    return body


def _base_event() -> list[str]:
    start = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    end = start + dt.timedelta(minutes=30)
    f = lambda v: v.strftime("%Y%m%dT%H%M%SZ")
    return [f"UID:uid-att@example.ru", f"SUMMARY:Планёрка",
            f"DTSTART:{f(start)}", f"DTEND:{f(end)}",
            "DTSTAMP:20261201T085412Z",
            "URL:https://us06web.zoom.us/j/9662572906"]


# ------------------------------------------------------------------ parse_ics

def test_parse_ics_extracts_individual_attendee():
    from mnema.core.scheduler import parse_ics
    ev = _base_event() + [
        'ATTENDEE;CN="Иванов И.И.";CUTYPE=INDIVIDUAL;PARTSTAT=ACCEPTED'
        ':mailto:ivanov@example.ru']
    events = parse_ics(_ics(ev))
    assert events[0]["attendees"] == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "ACCEPTED"}]


def test_parse_ics_skips_resource_attendees():
    from mnema.core.scheduler import parse_ics
    ev = _base_event() + [
        'ATTENDEE;CN="Zoom Vip";CUTYPE=RESOURCE;PARTSTAT=ACCEPTED'
        ':mailto:portal@example.ru']
    events = parse_ics(_ics(ev))
    assert events[0]["attendees"] == []


def test_parse_ics_missing_cutype_defaults_individual():
    from mnema.core.scheduler import parse_ics
    ev = _base_event() + ["ATTENDEE;CN=Петров:mailto:petrov@example.ru"]
    events = parse_ics(_ics(ev))
    assert events[0]["attendees"] == [
        {"name": "Петров", "email": "petrov@example.ru",
         "partstat": "NEEDS-ACTION"}]


def test_parse_ics_dedupes_by_email_case_insensitive():
    from mnema.core.scheduler import parse_ics
    ev = _base_event() + [
        'ATTENDEE;CN="Иванов И.И.";CUTYPE=INDIVIDUAL:mailto:Ivanov@example.ru',
        'ATTENDEE;CN="Иванов И.И.";CUTYPE=INDIVIDUAL:mailto:ivanov@example.ru']
    events = parse_ics(_ics(ev))
    assert events[0]["attendees"] == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "NEEDS-ACTION"}]


def test_parse_ics_skips_invalid_address_and_keeps_order():
    from mnema.core.scheduler import parse_ics
    ev = _base_event() + [
        'ATTENDEE;CN=Сидоров;CUTYPE=INDIVIDUAL:mailto:not-an-address',
        'ATTENDEE;CN="Иванов И.И.";CUTYPE=INDIVIDUAL:mailto:ivanov@example.ru']
    events = parse_ics(_ics(ev))
    assert events[0]["attendees"] == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "NEEDS-ACTION"}]


def test_parse_ics_event_without_attendees_has_empty_list():
    from mnema.core.scheduler import parse_ics
    events = parse_ics(_ics(_base_event()))
    assert events[0]["attendees"] == []


# ------------------------------------------------------------------ storage

def test_create_job_stores_cleaned_attendees(db):
    from mnema.core.jobs_api import create_job
    job = create_job(meeting_link="https://us06web.zoom.us/j/9662572906",
                     topic="Т",
                     attendees=[{"name": "  Иванов И.И.  ",
                                 "email": "Ivanov@Example.ru",
                                 "partstat": "accepted"},
                                {"name": "мусор", "email": "нет-собаки"}])
    assert job.attendees_json == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "ACCEPTED"}]


def test_create_job_attendee_partstat_defaults_needs_action(db):
    from mnema.core.jobs_api import create_job
    job = create_job(meeting_link="https://us06web.zoom.us/j/9662572906",
                     topic="Т",
                     attendees=[{"name": "Иванов", "email": "ivanov@example.ru"}])
    assert job.attendees_json == [
        {"name": "Иванов", "email": "ivanov@example.ru",
         "partstat": "NEEDS-ACTION"}]


def test_create_job_without_attendees_keeps_none(db):
    from mnema.core.jobs_api import create_job
    job = create_job(meeting_link="https://us06web.zoom.us/j/9662572906",
                     topic="Т")
    assert job.attendees_json is None


def test_create_job_clips_long_name_to_limit(db):
    from mnema.core.jobs_api import create_job
    from mnema.core.validation import ATTENDEE_NAME_MAX
    job = create_job(meeting_link="https://us06web.zoom.us/j/9662572906",
                     topic="Т",
                     attendees=[{"name": "А" * (ATTENDEE_NAME_MAX + 50),
                                 "email": "a@example.ru"}])
    assert len(job.attendees_json[0]["name"]) == ATTENDEE_NAME_MAX


def test_create_job_caps_attendee_count(db):
    from mnema.core.jobs_api import create_job
    from mnema.core.validation import ATTENDEE_MAX
    many = [{"name": f"N{i}", "email": f"u{i}@example.ru"}
            for i in range(ATTENDEE_MAX + 10)]
    job = create_job(meeting_link="https://us06web.zoom.us/j/9662572906",
                     topic="Т", attendees=many)
    assert len(job.attendees_json) == ATTENDEE_MAX


def test_update_job_none_attendees_keeps_saved(db):
    from mnema.core.jobs_api import create_job, update_job
    job = create_job(meeting_link="https://us06web.zoom.us/j/9662572906",
                     topic="Т",
                     attendees=[{"name": "Иванов", "email": "ivanov@example.ru"}])
    before = job.attendees_json
    updated = update_job(job.id, topic="Другая тема")
    assert updated.attendees_json == before


def test_update_job_replaces_attendees_list(db):
    from mnema.core.jobs_api import create_job, update_job
    job = create_job(meeting_link="https://us06web.zoom.us/j/9662572906",
                     topic="Т",
                     attendees=[{"name": "Иванов", "email": "ivanov@example.ru"}])
    updated = update_job(job.id, topic="Т",
                         attendees=[{"name": "Петров",
                                     "email": "petrov@example.ru",
                                     "partstat": "DECLINED"}])
    assert updated.attendees_json == [
        {"name": "Петров", "email": "petrov@example.ru",
         "partstat": "DECLINED"}]


def test_clean_attendees_is_idempotent(db):
    """Очистка повторного прогона не меняет результат: сравнение «изменились
    ли участники» в почте работает с одинаковыми формами (F2)."""
    from mnema.core.jobs_api import _clean_attendees
    raw = [{"name": "  Иванов И.И. ", "email": " Ivanov@Example.ru ",
            "partstat": "accepted"},
           {"name": "x" * 400, "email": "long@example.ru"},
           {"name": "без почты"}]
    once = _clean_attendees(raw)
    assert _clean_attendees(once) == once
    assert len(once[1]["name"]) == 255  # clip до ATTENDEE_NAME_MAX


# ------------------------------------------------------------------ import_ics

def test_import_ics_creates_job_with_attendees(db):
    from mnema.core.scheduler import import_ics
    ev = _base_event() + [
        'ATTENDEE;CN="Иванов И.И.";CUTYPE=INDIVIDUAL:mailto:ivanov@example.ru',
        'ATTENDEE;CN=Room;CUTYPE=RESOURCE:mailto:room@example.ru']
    n = import_ics(_ics(ev))
    assert n == 1
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from sqlalchemy import select
    with get_session() as s:
        job = s.scalars(select(Job)).one()
    assert job.attendees_json == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "NEEDS-ACTION"}]
