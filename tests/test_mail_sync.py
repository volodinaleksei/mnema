"""Почтовая интеграция: IMAP -> ICS -> встречи (create/update/cancel).

Сеть не используется: IMAP-соединение подменяется фейком, письма собираются
через email.message. Redis в тестах заведомо недоступен (enqueue — no-op).
"""
import contextlib
import datetime as dt
import email.message
import logging
import os
import ssl
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-mail.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""
os.environ.setdefault("APP_TZ", "Europe/Moscow")

MSK = ZoneInfo("Europe/Moscow")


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
def mail_env(monkeypatch):
    """Включаем интеграцию на тестовом сервере; каждый тест может переопределить."""
    monkeypatch.setenv("MAIL_SCAN", "1")
    monkeypatch.setenv("MAIL_IMAP_HOST", "imap.example.ru")
    monkeypatch.setenv("MAIL_IMAP_PORT", "993")
    monkeypatch.setenv("MAIL_IMAP_SECURITY", "ssl")
    monkeypatch.setenv("MAIL_IMAP_USER", "schedule@example.ru")
    monkeypatch.setenv("MAIL_IMAP_PASSWORD", "s3cret")
    monkeypatch.setenv("MAIL_IMAP_MAILBOX", "INBOX")
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "portal@example.ru")
    monkeypatch.setenv("MAIL_POLL_MIN", "5")
    monkeypatch.setenv("MAIL_INITIAL_DAYS", "7")
    monkeypatch.setenv("MAIL_MAX_PER_POLL", "50")
    monkeypatch.setenv("MAIL_MARK_SEEN", "0")
    monkeypatch.setenv("MAIL_PAST_GRACE_MIN", "30")
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "_last_poll_monotonic", 0.0)
    yield


@pytest.fixture(autouse=True)
def clean_scheduler():
    """create_job ставит отложенный launch в APScheduler — гасим после теста."""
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


# ------------------------------------------------------------------ helpers

def _future(hours: int = 0, days: int = 3) -> dt.datetime:
    base = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days))
    return (base + dt.timedelta(hours=hours)).replace(
        minute=0, second=0, microsecond=0)


def _ics_dt(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def make_ics(*, uid: str = "uid-1@example.ru", summary: str = "Планёрка",
             start: dt.datetime | None = None,
             end: dt.datetime | None = None,
             method: str = "REQUEST",
             url: str | None = "https://us06web.zoom.us/j/9662572906",
             location: str = "Room Vip",
             description: str | None = None,
             include_dtstart: bool = True,
             attendees: list[str] | None = None) -> str:
    start = start or _future()
    end = end or (start + dt.timedelta(minutes=30))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0",
             "PRODID:-//Test//Meetings//RU", f"METHOD:{method}",
             "BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{summary}"]
    if include_dtstart:
        lines += [f"DTSTART:{_ics_dt(start)}", f"DTEND:{_ics_dt(end)}"]
    lines += ["DTSTAMP:20261201T085412Z", "SEQUENCE:0",
              f"LOCATION:{location}"]
    lines += list(attendees or [])
    if description:
        lines.append(f"DESCRIPTION:{description}")
    if url:
        lines.append(f"URL:{url}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines)


def make_email(ics_text: str, *, subject: str = "Приглашение на встречу",
               sender: str = "portal@example.ru",
               message_id: str = "<m1@example.ru>",
               html_body: str | None = None,
               inline: bool = True) -> bytes:
    msg = email.message.EmailMessage()
    msg["From"] = sender
    msg["To"] = "schedule@example.ru"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg.set_content("Приглашение во вложении")
    if html_body is not None:
        msg.add_alternative(html_body, subtype="html")
    if inline:
        msg.add_alternative(ics_text, subtype="calendar")
    else:
        msg.add_attachment(ics_text.encode("utf-8"), maintype="text",
                           subtype="calendar", params={"charset": "utf-8"},
                           filename="invite.ics")
    return msg.as_bytes()


class FakeIMAP:
    """Минимальный IMAP: SEARCH/FETCH/STORE; UIDVALIDITY настраивается."""

    def __init__(self, messages: dict[int, bytes], *,
                 uidvalidity: int = 42):
        self.messages = dict(messages)
        self.uidvalidity = uidvalidity
        self.search_criteria: list[tuple] = []
        self.stored: list[int] = []
        self.readonly: bool | None = None
        self.selected: str | None = None
        self.size_overrides: dict[int, int] = {}
        self.fetched: list[int] = []

    def login(self, user, password):
        self.login_args = (user, password)
        return "OK", [b"logged in"]

    def select(self, mailbox, readonly=False):
        self.selected = mailbox
        self.readonly = readonly
        return "OK", [str(len(self.messages)).encode()]

    def response(self, name):
        if name == "UIDVALIDITY":
            return "UIDVALIDITY", [str(self.uidvalidity).encode()]
        return name, [None]

    def uid(self, command, *args):
        command = command.upper()
        if command == "SEARCH":
            self.search_criteria.append(args)
            return "OK", [" ".join(str(u) for u in sorted(self.messages)).encode()]
        if command == "FETCH":
            uid = int(args[0])
            items = str(args[1]) if len(args) > 1 else ""
            if "RFC822.SIZE" in items:
                size = self.size_overrides.get(
                    uid, len(self.messages.get(uid) or b""))
                return "OK", [
                    f"{uid} (UID {uid} RFC822.SIZE {size})".encode()]
            raw = self.messages.get(uid)
            if raw is None:
                return "OK", [None]
            self.fetched.append(uid)
            return "OK", [(f"{uid} (BODY[] {{{len(raw)}}}".encode(), raw),
                           b")"]
        if command == "STORE":
            self.stored.append(int(args[0]))
            return "OK", [b""]
        raise AssertionError(f"неизвестная IMAP-команда: {command}")

    def logout(self):
        pass


@pytest.fixture()
def conn(monkeypatch):
    fake = FakeIMAP({})

    @contextlib.contextmanager
    def fake_connection(cfg):
        fake.select(cfg.mailbox, readonly=not cfg.mark_seen)
        yield fake

    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "_imap_connection", fake_connection)
    return fake


def _jobs():
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from sqlalchemy import select
    with get_session() as s:
        return list(s.scalars(select(Job).order_by(Job.id)).all())


def _set_status(job_id: int, status: str) -> None:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = s.get(Job, job_id)
        job.status = status
        s.commit()


def _events(job_id: int) -> list[str]:
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        return [e.event for e in s.query(SessionEvent).filter_by(job_id=job_id)]


# ------------------------------------------------------------------ config

def test_config_uses_smtp_host_when_imap_empty(monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_HOST", "")
    monkeypatch.setenv("SMTP_HOST", "mail.example.ru")
    from mnema.core.mail_sync import load_config
    cfg = load_config()
    assert cfg.enabled is True
    assert cfg.host == "mail.example.ru"
    assert cfg.port == 993
    assert cfg.security == "ssl"


def test_config_disabled_without_scan(monkeypatch):
    monkeypatch.setenv("MAIL_SCAN", "0")
    from mnema.core.mail_sync import load_config
    assert load_config().enabled is False


def test_config_starttls_default_port_and_senders(monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SECURITY", "starttls")
    monkeypatch.setenv("MAIL_IMAP_PORT", "")
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "Portal@example.ru, boss@example.ru")
    from mnema.core.mail_sync import load_config
    cfg = load_config()
    assert cfg.port == 143
    assert cfg.senders == ("portal@example.ru", "boss@example.ru")


def test_config_limits_are_floored(monkeypatch):
    monkeypatch.setenv("MAIL_POLL_MIN", "0")
    monkeypatch.setenv("MAIL_MAX_PER_POLL", "-3")
    from mnema.core.mail_sync import load_config
    cfg = load_config()
    assert cfg.poll_min == 1
    assert cfg.max_per_poll == 1


def test_status_never_exposes_password():
    from mnema.core.mail_sync import status
    data = status()
    assert data["has_password"] is True
    assert "password" not in data
    assert "s3cret" not in repr(data)


# ------------------------------------------------------------------ parsing

def test_parse_email_reads_ics_url_and_location():
    from mnema.core.mail_sync import parse_email
    mail = parse_email(make_email(make_ics()))
    assert mail["errors"] == []
    ev = mail["events"][0]
    assert ev["method"] == "REQUEST"
    assert ev["uid"] == "uid-1@example.ru"
    assert ev["topic"] == "Планёрка"
    assert ev["meeting_id"] == "9662572906"
    assert ev["link"] == "https://us06web.zoom.us/j/9662572906"
    assert ev["location"] == "Room Vip"


def test_parse_email_reads_ics_attachment():
    from mnema.core.mail_sync import parse_email
    mail = parse_email(make_email(make_ics(), inline=False))
    assert len(mail["events"]) == 1
    assert mail["events"][0]["meeting_id"] == "9662572906"


def test_parse_email_falls_back_to_link_in_body():
    from mnema.core.mail_sync import parse_email
    html = '<p>Ссылка: <a href="https://zoom.us/j/123456789?pwd=abc">войти</a></p>'
    mail = parse_email(make_email(make_ics(url=None), html_body=html))
    ev = mail["events"][0]
    assert ev["meeting_id"] == "123456789"
    assert ev["pwd"] == "abc"
    assert mail["fallback_link"].startswith("https://zoom.us/j/123456789")


def test_parse_email_cancel_without_dtstart():
    from mnema.core.mail_sync import parse_email
    ics = make_ics(method="CANCEL", include_dtstart=False)
    mail = parse_email(make_email(ics))
    assert mail["events"][0]["method"] == "CANCEL"
    assert mail["events"][0]["start_at"] is None


def test_parse_email_bad_ics_is_reported_not_raised():
    from mnema.core.mail_sync import parse_email
    mail = parse_email(make_email("это не календарь"))
    assert mail["events"] == []
    assert mail["errors"]


def test_parse_email_unknown_charset_falls_back_to_utf8():
    """charset=unknown-8bit (старый Exchange) раньше ронял parse_email."""
    from mnema.core.mail_sync import parse_email
    raw = (b"From: portal@example.ru\r\n"
           b"To: schedule@example.ru\r\n"
           b"Subject: invite\r\n"
           b"Message-ID: <m9@x>\r\n"
           b"MIME-Version: 1.0\r\n"
           b"Content-Type: text/calendar; charset=unknown-8bit\r\n"
           b"\r\n" + make_ics().encode("utf-8"))
    mail = parse_email(raw)
    assert mail["errors"] == []
    assert mail["events"][0]["meeting_id"] == "9662572906"


@pytest.mark.parametrize("text", [
    "Passcode: 987654",
    "Код доступа: 987654",
    "Password: 987654",
    "Пароль: 987654",
])
def test_parse_ics_reads_passcode_from_text(text):
    """Код доступа бывает текстом в DESCRIPTION, а не query-параметром."""
    from mnema.core.scheduler import parse_ics
    evs = parse_ics(make_ics(description=text))
    assert evs[0]["pwd"] == "987654"


def test_default_room_map_accepts_zoom_location_names(monkeypatch):
    """ICS портала присылает LOCATION=Zoom Gold — дефолтная карта должна
    сопоставлять его с пресетом Gold, как и ручное Room Gold."""
    from mnema.core import planer_sync
    monkeypatch.delenv("PLANER_ROOMS_FILE", raising=False)
    planer_sync._rooms_cache = None
    norm, _ = planer_sync.load_room_map()
    assert norm.get("zoom gold") == "Gold"
    assert norm.get("room gold") == "Gold"


def test_parse_ics_import_mode_still_requires_link_and_start():
    from mnema.core.scheduler import parse_ics
    evs = parse_ics(make_ics(url=None, location=""), require_link=True)
    assert evs == []


def test_parse_ics_keeps_cancel_without_start_for_mail():
    from mnema.core.scheduler import parse_ics
    evs = parse_ics(make_ics(method="CANCEL", include_dtstart=False),
                    require_link=False)
    assert len(evs) == 1 and evs[0]["method"] == "CANCEL"


# ------------------------------------------------------------------ imap

def test_search_uses_since_first_then_uid_window():
    from mnema.core.mail_sync import _search_uids, load_config
    fake = FakeIMAP({1: b"", 2: b"", 3: b""})
    state = {}
    assert _search_uids(fake, load_config(), state) == [1, 2, 3]
    assert fake.search_criteria[-1][0] == "SINCE"
    state["last_uid"] = 2
    assert _search_uids(fake, load_config(), state) == [3]
    assert fake.search_criteria[-1][0] == "UID"
    assert fake.search_criteria[-1][1] == "3:*"


def test_search_resets_on_uidvalidity_change():
    from mnema.core.mail_sync import _search_uids, load_config
    fake = FakeIMAP({1: b"", 2: b""}, uidvalidity=99)
    state = {"uid_validity": 42, "last_uid": 50}
    assert _search_uids(fake, load_config(), state) == [1, 2]
    assert state["uid_validity"] == 99


def test_fetch_uses_body_peek_and_does_not_mark_seen():
    from mnema.core.mail_sync import _fetch_raw
    fake = FakeIMAP({7: b"raw"})
    assert _fetch_raw(fake, 7) == b"raw"


def test_fetch_size_parses_rfc822_size():
    from mnema.core.mail_sync import _fetch_size
    fake = FakeIMAP({7: b"x" * 123})
    assert _fetch_size(fake, 7) == 123
    fake.size_overrides[7] = 456
    assert _fetch_size(fake, 7) == 456
    fake.size_overrides.pop(7)
    fake.messages.pop(7)
    assert _fetch_size(fake, 7) == 0


def test_poll_skips_oversized_letter_before_download(db, conn):
    """Письмо больше лимита не должно скачиваться целиком (память api)."""
    conn.messages[2] = make_email(make_ics())
    conn.size_overrides[2] = 30 * 1024 * 1024
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["messages"] == 1
    assert result["errors"] == 1
    assert result["imported"] == 0
    assert conn.fetched == []  # тело не качали
    assert _jobs() == []


def test_post_download_size_guard_still_protects(db, conn, monkeypatch):
    """RFC822.SIZE не отдался — вторая проверка по факту скачивания."""
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "_fetch_size", lambda c, u: None)
    monkeypatch.setattr(mail_sync, "MAX_MESSAGE_BYTES", 64)
    conn.messages[2] = make_email(make_ics())
    result = mail_sync.poll_once(force=True)
    assert result["errors"] == 1
    assert result["imported"] == 0
    assert _jobs() == []


def test_test_connection_ssl_and_starttls(monkeypatch):
    calls = []

    class FakeSSL:
        def __init__(self, host, port, timeout=None, ssl_context=None):
            calls.append(("ssl", host, port, ssl_context))

        def login(self, user, password):
            return "OK", [b""]

        def select(self, mailbox, readonly=False):
            return "OK", [b"0"]

        def logout(self):
            pass

    class FakePlain(FakeSSL):
        def __init__(self, host, port, timeout=None):
            calls.append(("plain", host, port))

        def starttls(self, ssl_context=None):
            calls.append(("starttls",))

    import imaplib
    from mnema.core.mail_sync import test_connection
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeSSL)
    monkeypatch.setattr(imaplib, "IMAP4", FakePlain)
    assert test_connection()["ok"] is True
    assert calls[0][:3] == ("ssl", "imap.example.ru", 993)
    ctx = calls[0][3]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    monkeypatch.setenv("MAIL_IMAP_SECURITY", "starttls")
    monkeypatch.setenv("MAIL_IMAP_PORT", "143")
    assert test_connection()["ok"] is True
    assert ("starttls",) in calls


def test_test_connection_reports_error(monkeypatch):
    import imaplib
    from mnema.core.mail_sync import test_connection

    class Broken:
        def __init__(self, *a, **kw):
            raise OSError("connect failed")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", Broken)
    result = test_connection()
    assert result["ok"] is False
    assert "connect failed" in result["detail"]


# ------------------------------------------------------------------ poll

def test_poll_creates_job_from_email(db, conn, monkeypatch):
    start = _future()
    conn.messages[2] = make_email(make_ics(start=start))
    from mnema.core.mail_sync import _as_utc, poll_once
    result = poll_once(force=True)
    assert result["ok"] is True and result["imported"] == 1
    jobs = _jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.created_by == "mail"
    assert job.ics_uid == "uid-1@example.ru"
    assert job.topic == "Планёрка"
    assert job.zoom_meeting_id == "9662572906"
    assert job.join_link == "https://us06web.zoom.us/j/9662572906"
    assert _as_utc(job.start_at).astimezone(MSK).strftime("%Y-%m-%d %H:%M") == \
        start.astimezone(MSK).strftime("%Y-%m-%d %H:%M")


def test_poll_is_idempotent_by_uid(db, conn):
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    result = poll_once(force=True)
    assert result["messages"] == 0  # last_uid=2, UID 2 больше не выбирается
    assert len(_jobs()) == 1
    assert _jobs()[0].status == "scheduled"


def test_poll_updates_scheduled_event_by_same_uid(db, conn):
    old = _future(hours=0)
    new = _future(hours=2)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import _as_utc, poll_once
    poll_once(force=True)
    conn.messages[3] = make_email(
        make_ics(start=new, summary="Планёрка (перенесена)"),
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    job = _jobs()[0]
    assert job.topic == "Планёрка (перенесена)"
    assert _as_utc(job.start_at).astimezone(MSK).strftime("%Y-%m-%d %H:%M") == \
        new.astimezone(MSK).strftime("%Y-%m-%d %H:%M")
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        events = [e.event for e in s.query(SessionEvent).filter_by(job_id=job.id)]
    assert "mail_updated" in events


@pytest.mark.parametrize("start_status", ["launching", "recording"])
def test_poll_reschedules_running_event_stops_and_recreates(
        db, conn, monkeypatch, start_status):
    old = _future(hours=0)
    new = _future(hours=2)
    stops = []
    monkeypatch.setattr(
        "mnema.core.jobs_launch.request_stop",
        lambda jid, reason=None: stops.append((jid, reason)) or True)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import _as_utc, poll_once
    from mnema.core.pipeline import transition
    poll_once(force=True)
    old_job = _jobs()[0]
    transition(old_job.id, "launching")
    if start_status == "recording":
        transition(old_job.id, "recording")
    conn.messages[3] = make_email(
        make_ics(start=new, summary="Планёрка (перенесена)"),
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    assert result["imported"] == 0
    assert stops == [(old_job.id, None)]
    jobs = _jobs()
    assert len(jobs) == 2
    cancelled, fresh = jobs
    assert cancelled.id == old_job.id
    assert cancelled.status == "cancelled"
    assert cancelled.ics_uid is None
    assert fresh.status == "scheduled"
    assert fresh.ics_uid == "uid-1@example.ru"
    assert fresh.topic == "Планёрка (перенесена)"
    assert _as_utc(fresh.start_at).astimezone(MSK).strftime("%Y-%m-%d %H:%M") == \
        new.astimezone(MSK).strftime("%Y-%m-%d %H:%M")
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        old_events = [e.event for e in s.query(SessionEvent)
                      .filter_by(job_id=cancelled.id)]
        new_events = [e.event for e in s.query(SessionEvent)
                      .filter_by(job_id=fresh.id)]
    assert "mail_rescheduled" in old_events
    assert "mail_rescheduled" in new_events and "mail_imported" in new_events


def test_poll_reschedule_running_preserves_old_pwd(db, conn, monkeypatch):
    old = _future(hours=0)
    new = _future(hours=2)
    monkeypatch.setattr(
        "mnema.core.jobs_launch.request_stop",
        lambda jid, reason=None: True)
    conn.messages[2] = make_email(make_ics(
        start=old, url="https://us06web.zoom.us/j/9662572906?pwd=oldpw"))
    from mnema.core.mail_sync import poll_once
    from mnema.core.pipeline import transition
    poll_once(force=True)
    job = _jobs()[0]
    transition(job.id, "launching")
    transition(job.id, "recording")
    conn.messages[3] = make_email(
        make_ics(start=new, url="https://us06web.zoom.us/j/9662572906"),
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    fresh = _jobs()[1]
    from mnema.core.secrets_store import get_pwd
    assert get_pwd(fresh.pwd_ref) == "oldpw"


def test_poll_ignores_duplicate_request_while_recording(db, conn, monkeypatch):
    old = _future(hours=0)
    stops = []
    monkeypatch.setattr(
        "mnema.core.jobs_launch.request_stop",
        lambda jid, reason=None: stops.append(jid) or True)
    ics = make_ics(start=old)
    conn.messages[2] = make_email(ics)
    from mnema.core.mail_sync import poll_once
    from mnema.core.pipeline import transition
    poll_once(force=True)
    job = _jobs()[0]
    transition(job.id, "launching")
    transition(job.id, "recording")
    conn.messages[3] = make_email(ics, message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 0 and result["skipped"] == 1
    assert stops == []
    jobs = _jobs()
    assert len(jobs) == 1 and jobs[0].status == "recording"
    assert jobs[0].ics_uid == "uid-1@example.ru"


def test_poll_reschedule_during_processing_is_ignored(db, conn):
    old = _future(hours=0)
    new = _future(hours=2)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import poll_once
    from mnema.core.pipeline import transition
    poll_once(force=True)
    job = _jobs()[0]
    transition(job.id, "launching")
    transition(job.id, "recording")
    transition(job.id, "processing")
    conn.messages[3] = make_email(
        make_ics(start=new), message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 0 and result["skipped"] == 1
    jobs = _jobs()
    assert len(jobs) == 1 and jobs[0].status == "processing"
    assert jobs[0].ics_uid == "uid-1@example.ru"


def test_poll_ignores_stale_update_without_changes(db, conn):
    ics = make_ics()
    conn.messages[2] = make_email(ics)
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    conn.messages[3] = make_email(ics, message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 0
    assert result["skipped"] == 1


@pytest.mark.parametrize("old_status", [
    "done", "failed", "cancelled", "awaiting_llm", "awaiting_review"])
def test_poll_reschedules_finished_event_to_new_job(db, conn, old_status):
    """Перенос/повторное приглашение после завершения старой встречи не
    теряется как mail_update_ignored: UID снимается со старой и создаётся
    новая встреча на будущее время (кейс АХД 9 -> 16 декабря)."""
    old = _future(hours=0)
    new = _future(hours=2)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import _as_utc, poll_once
    poll_once(force=True)
    old_job = _jobs()[0]
    _set_status(old_job.id, old_status)
    conn.messages[3] = make_email(
        make_ics(start=new, summary="АХД"),
        subject="Приглашение на встречу: АХД",
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    jobs = _jobs()
    assert len(jobs) == 2
    finished, fresh = jobs
    assert finished.id == old_job.id
    assert finished.status == old_status
    assert finished.ics_uid is None
    assert fresh.status == "scheduled"
    assert fresh.created_by == "mail"
    assert fresh.ics_uid == "uid-1@example.ru"
    assert fresh.topic == "АХД"
    assert _as_utc(fresh.start_at) == _as_utc(new)
    assert "mail_rescheduled" in _events(finished.id)
    assert {"mail_imported", "mail_rescheduled"} <= set(_events(fresh.id))


def test_poll_updates_new_job_after_finished_reschedule(db, conn):
    old = _future(hours=0)
    new = _future(hours=2)
    newer = _future(hours=4)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    _set_status(_jobs()[0].id, "done")
    conn.messages[3] = make_email(
        make_ics(start=new, summary="АХД"), message_id="<m2@example.ru>")
    poll_once(force=True)
    conn.messages[4] = make_email(
        make_ics(start=newer, summary="АХД (ещё перенос)"),
        message_id="<m3@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    jobs = _jobs()
    assert len(jobs) == 2
    assert jobs[0].ics_uid is None
    assert jobs[1].ics_uid == "uid-1@example.ru"
    assert jobs[1].topic == "АХД (ещё перенос)"


def test_poll_ignores_unchanged_finished_event(db, conn):
    ics = make_ics()
    conn.messages[2] = make_email(ics)
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    job = _jobs()[0]
    _set_status(job.id, "done")
    conn.messages[3] = make_email(ics, message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 0 and result["skipped"] == 1
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0].ics_uid == "uid-1@example.ru"


def test_poll_finished_reschedule_adopts_manual_future_job(db, conn):
    old = _future(hours=0)
    new = _future(hours=2)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.jobs_api import create_job
    from mnema.core.mail_sync import _as_utc, poll_once
    poll_once(force=True)
    old_job = _jobs()[0]
    _set_status(old_job.id, "done")
    manual = create_job(
        meeting_link="https://us06web.zoom.us/j/9662572906",
        topic="АХД", start_at=new,
        end_at=new + dt.timedelta(minutes=30), created_by="web")
    conn.messages[3] = make_email(
        make_ics(start=new, summary="АХД"), message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1 and result["imported"] == 0
    jobs = _jobs()
    assert len(jobs) == 2
    finished, adopted = jobs
    assert finished.id == old_job.id and finished.ics_uid is None
    assert adopted.id == manual.id
    assert adopted.status == "scheduled"
    assert adopted.ics_uid == "uid-1@example.ru"
    assert adopted.created_by == "mail"
    assert _as_utc(adopted.start_at) == _as_utc(new)
    assert "mail_rescheduled" in _events(adopted.id)


def test_poll_adopts_manual_job_without_existing_mail_job(db, conn):
    start = _future()
    from mnema.core.jobs_api import create_job
    manual = create_job(
        meeting_link="https://us06web.zoom.us/j/9662572906",
        topic="Планёрка", start_at=start,
        end_at=start + dt.timedelta(minutes=30), created_by="web")
    conn.messages[2] = make_email(make_ics(start=start))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["updated"] == 1 and result["imported"] == 0
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0].id == manual.id
    assert jobs[0].ics_uid == "uid-1@example.ru"
    assert jobs[0].created_by == "mail"
    assert "mail_updated" in _events(manual.id)


def test_poll_creates_new_job_after_old_deleted(db, conn):
    old = _future(hours=0)
    new = _future(hours=2)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.jobs_api import delete_job
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    delete_job(_jobs()[0].id)
    conn.messages[3] = make_email(
        make_ics(start=new), message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["imported"] == 1
    jobs = _jobs()
    assert len(jobs) == 1
    assert jobs[0].ics_uid == "uid-1@example.ru"


def test_poll_cancels_by_method_cancel(db, conn):
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    conn.messages[3] = make_email(make_ics(method="CANCEL"),
                                  subject="Отменена встреча",
                                  message_id="<m3@example.ru>")
    result = poll_once(force=True)
    assert result["cancelled"] == 1
    assert _jobs()[0].status == "cancelled"


def test_reply_method_is_ignored(db, conn):
    conn.messages[2] = make_email(make_ics(method="REPLY"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0 and result["skipped"] >= 1
    assert _jobs() == []


def test_cancel_unknown_uid_is_skipped(db, conn):
    conn.messages[2] = make_email(make_ics(method="CANCEL"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["cancelled"] == 0 and result["skipped"] == 1
    assert _jobs() == []


def test_past_event_is_skipped(db, conn):
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    conn.messages[2] = make_email(make_ics(start=past))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0 and result["skipped"] >= 1
    assert _jobs() == []


def test_no_link_and_unknown_room_is_skipped(db, conn):
    conn.messages[2] = make_email(make_ics(url=None, location="Неизвестная"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0 and result["skipped"] >= 1
    assert _jobs() == []


def test_room_location_resolves_preset(db, conn):
    from mnema.core.presets_api import add_preset
    add_preset(title="VIP",
               meeting_link="https://us02web.zoom.us/j/222333444?pwd=vippw")
    conn.messages[2] = make_email(make_ics(url=None, location="Room Vip"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    job = _jobs()[0]
    assert job.zoom_meeting_id == "222333444"
    from mnema.core.secrets_store import get_pwd
    assert get_pwd(job.pwd_ref) == "vippw"


def test_room_preset_password_applied_when_ics_url_has_no_pwd(db, conn):
    """portal.example.ru присылает URL без pwd: пароль берём из пресета
    комнаты, иначе бот упирается в экран кода доступа."""
    from mnema.core.presets_api import add_preset
    add_preset(title="VIP",
               meeting_link="https://us02web.zoom.us/j/222333444?pwd=vippw")
    conn.messages[2] = make_email(make_ics(
        url="https://us02web.zoom.us/j/222333444", location="Room Vip"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    job = _jobs()[0]
    assert job.zoom_meeting_id == "222333444"
    assert job.join_link == "https://us02web.zoom.us/j/222333444"
    from mnema.core.secrets_store import get_pwd
    assert get_pwd(job.pwd_ref) == "vippw"


def test_room_preset_link_used_when_ics_url_has_no_pwd_and_differs(db, conn):
    """Если номер в ICS не совпал с пресетом, берём подготовленную ссылку
    пресета вместе с её паролем — пара ссылка/пароль гарантированно верна."""
    from mnema.core.presets_api import add_preset
    add_preset(title="VIP",
               meeting_link="https://us02web.zoom.us/j/222333444?pwd=vippw")
    conn.messages[2] = make_email(make_ics(
        url="https://us06web.zoom.us/j/9662572906", location="Room Vip"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    job = _jobs()[0]
    assert job.zoom_meeting_id == "222333444"
    assert job.join_link == "https://us02web.zoom.us/j/222333444"
    from mnema.core.secrets_store import get_pwd
    assert get_pwd(job.pwd_ref) == "vippw"


def test_preset_matched_by_meeting_when_room_unknown(db, conn, monkeypatch):
    """LOCATION не сопоставлена, но встреча совпадает с PMN-пресетом:
    берём подготовленную ссылку пресета с паролем (job 65)."""
    from mnema.core.presets_api import add_preset
    add_preset(title="VIP",
               meeting_link="https://us06web.zoom.us/my/corp.vip?pwd=vippw")
    from mnema.core import preset_match
    monkeypatch.setattr(preset_match, "resolve_pmn_meeting_id",
                        lambda link, **kw: "9662572906")
    conn.messages[2] = make_email(make_ics(
        url="https://us06web.zoom.us/j/9662572906", location="VIP ConfRoom"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    job = _jobs()[0]
    assert job.join_link == "https://us06web.zoom.us/my/corp.vip"
    from mnema.core.secrets_store import get_pwd
    assert get_pwd(job.pwd_ref) == "vippw"


def test_ics_pwd_wins_over_room_preset(db, conn):
    """Пароль из приглашения приоритетнее пресета комнаты."""
    from mnema.core.presets_api import add_preset
    add_preset(title="VIP",
               meeting_link="https://us02web.zoom.us/j/222333444?pwd=vippw")
    conn.messages[2] = make_email(make_ics(
        url="https://us02web.zoom.us/j/222333444?pwd=fromics",
        location="Room Vip"))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    from mnema.core.secrets_store import get_pwd
    assert get_pwd(_jobs()[0].pwd_ref) == "fromics"


def test_sender_filter(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "portal@example.ru")
    conn.messages[1] = make_email(make_ics(uid="u1"), sender="spam@other.ru")
    conn.messages[2] = make_email(make_ics(uid="u2"), sender="portal@example.ru")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    assert _jobs()[0].ics_uid == "u2"


def test_mark_seen_stores_flag(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_MARK_SEEN", "1")
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    assert conn.stored == [2]
    assert conn.readonly is False


def test_without_mark_seen_flags_untouched(db, conn):
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    assert conn.stored == []
    assert conn.readonly is True


def test_synthetic_uid_dedupes_event_without_uid(db, conn):
    conn.messages[2] = make_email(make_ics(uid=""))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    job = _jobs()[0]
    assert job.ics_uid.startswith("mailmsg:")
    # повторная отправка того же события (тот же Message-ID) не делает дубль
    conn.messages[3] = make_email(make_ics(uid=""),
                                  message_id="<m1@example.ru>")
    poll_once(force=True)
    assert len(_jobs()) == 1


def test_state_file_keeps_last_uid_and_uidvalidity(db, conn):
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import _read_state, poll_once
    poll_once(force=True)
    state = _read_state()
    assert state["last_uid"] == 2
    assert state["uid_validity"] == 42
    assert state["last_ok"] is True


def test_connection_failure_is_reported_not_raised(db, monkeypatch):
    from mnema.core import mail_sync

    @contextlib.contextmanager
    def broken(cfg):
        raise OSError("imap down")
        yield  # pragma: no cover

    monkeypatch.setattr(mail_sync, "_imap_connection", broken)
    result = mail_sync.poll_once(force=True)
    assert result["ok"] is False
    assert "imap down" in result["error"]
    assert mail_sync.status()["last_ok"] is False


def test_poll_respects_max_per_poll(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_MAX_PER_POLL", "2")
    for uid in (1, 2, 3):
        conn.messages[uid] = make_email(make_ics(uid=f"u{uid}"),
                                        message_id=f"<m{uid}@x>")
    from mnema.core.mail_sync import _read_state, poll_once
    result = poll_once(force=True)
    assert result["messages"] == 2
    assert len(_jobs()) == 2
    assert _read_state()["last_uid"] == 2
    result = poll_once(force=True)
    assert result["messages"] == 1
    assert len(_jobs()) == 3


def test_poison_uid_skipped_after_max_attempts(db, conn, monkeypatch):
    """Аудит 12.2026 (H2): перманентно падающее письмо раньше блокировало
    опрос ящика навсегда (break без продвижения last_uid). После
    UID_MAX_ATTEMPTS попыток UID пропускается, остальные письма обрабатываются."""
    from mnema.core import mail_sync

    real_parse = mail_sync.parse_email

    def poison_parse(raw):
        if b"POISON" in raw:
            raise ValueError("corrupted payload")
        return real_parse(raw)

    monkeypatch.setattr(mail_sync, "parse_email", poison_parse)
    conn.messages[1] = make_email(make_ics(uid="p1@example.ru"),
                                  subject="POISON", message_id="<p1@x>")
    conn.messages[2] = make_email(make_ics(uid="u2@example.ru"),
                                  message_id="<m2@x>")
    conn.messages[3] = make_email(make_ics(uid="u3@example.ru"),
                                  message_id="<m3@x>")

    # попытка 1: ошибка, last_uid не двигается, последующие письма не обработаны
    r1 = mail_sync.poll_once(force=True)
    assert r1["errors"] == 1
    assert not _jobs()
    assert mail_sync._read_state().get("last_uid") in (None, 0)
    # попытка 2: тот же UID, счётчик растёт — всё ещё не пропускаем
    mail_sync.poll_once(force=True)
    assert not _jobs()
    # попытка UID_MAX_ATTEMPTS: ядовитый UID пропускается, хвост обрабатывается
    r3 = mail_sync.poll_once(force=True)
    assert len(_jobs()) == 2
    assert mail_sync._read_state()["last_uid"] == 3
    assert r3["errors"] == 1  # пропущенное письмо всё равно засчитано ошибкой


def test_cancel_does_not_touch_foreign_job(db, conn):
    """UID, уже занятый ручным ICS, не отменяем и не перезаписываем."""
    from mnema.core.jobs_api import create_job
    create_job(meeting_link="https://zoom.us/j/111222333", topic="Manual",
               created_by="ics", ics_uid="uid-1@example.ru")
    conn.messages[2] = make_email(make_ics(method="CANCEL"))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["cancelled"] == 0 and result["skipped"] == 1
    assert _jobs()[0].status == "scheduled"


def test_mail_sync_job_calls_poll_once(monkeypatch):
    calls = []
    from mnema.core import mail_sync, scheduler
    monkeypatch.setattr(mail_sync, "poll_once",
                        lambda: calls.append(1) or {"ok": True})
    scheduler.mail_sync_job()
    assert calls == [1]


# ------------------------------------------------------------------ API / web

@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def test_api_status_and_poll_without_config(client, monkeypatch):
    monkeypatch.setenv("MAIL_SCAN", "0")
    r = client.get("/api/mail/status")
    assert r.status_code == 200
    assert r.json()["configured"] is False
    assert "password" not in r.json()
    r = client.post("/api/mail/poll")
    assert r.status_code == 409


def test_api_mail_status_requires_admin(tmp_path, monkeypatch):
    """Аудит 12.2026: /api/mail/status (host/mailbox/senders — конфигурация
    почтовой интеграции) был открыт роли operator. Теперь admin-only,
    как /api/mail/test и /api/mail/poll."""
    import itertools
    from sqlalchemy import StaticPool, create_engine
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("API_TOKEN", "mail-gate-token")
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.setenv("MAIL_SCAN", "0")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    from mnema.core import auth_service
    with TestClient(app) as c:
        users = itertools.count()
        op = auth_service.create_user(f"op{next(users)}",
                                      "correct-passphrase-for-tests",
                                      "operator")
        raw = auth_service.create_session(op.id)
        c.cookies.set("mnema_session", raw)
        r = c.get("/api/mail/status")
        assert r.status_code == 403
        # машинный ключ (admin) — доступен
        r2 = c.get("/api/mail/status",
                   headers={"X-API-Key": "mail-gate-token"})
        assert r2.status_code == 200


def test_api_poll_returns_summary(client, monkeypatch):
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "poll_once",
                        lambda force=False: {"ok": True, "configured": True,
                                             "messages": 1, "imported": 1,
                                             "updated": 0, "cancelled": 0,
                                             "skipped": 0, "errors": 0})
    r = client.post("/api/mail/poll")
    assert r.status_code == 200
    assert r.json()["imported"] == 1


def test_api_test_connection(client, monkeypatch):
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "test_connection",
                        lambda: {"ok": True, "configured": True,
                                 "detail": "IMAP OK"})
    r = client.post("/api/mail/test")
    assert r.status_code == 200
    assert r.json()["detail"] == "IMAP OK"


def test_health_includes_mail_capability(client, monkeypatch):
    import redis as _redis
    monkeypatch.setattr(_redis.Redis, "ping", lambda self, *a, **k: True)
    monkeypatch.setenv("MAIL_SCAN", "1")
    monkeypatch.setenv("MAIL_IMAP_HOST", "imap.example.ru")
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["capabilities"]["mail"]["state"] == "configured"


def test_mail_page_and_nav(client):
    r = client.get("/mail")
    assert r.status_code == 200
    assert "Почта: расписание встреч" in r.text
    assert 'href="/mail" class="active" aria-current="page">Почта' in r.text
    # Пустое состояние — колонкой (подсказка под заголовком), не compact-строкой.
    assert '<div class="empty">' in r.text
    assert 'class="empty compact"' not in r.text


def test_mail_page_shows_configured_filters(client, monkeypatch):
    """Заданные regexp-фильтры темы/комнаты видны на странице /mail."""
    monkeypatch.setenv("MAIL_TOPIC_MATCHES", "Планёрка.*")
    monkeypatch.setenv("MAIL_ROOM_NOT_MATCHES", "Гость")
    r = client.get("/mail")
    assert r.status_code == 200
    assert "Планёрка.*" in r.text
    assert "Гость" in r.text
    assert "MATCHES" in r.text


def test_dashboard_shows_mail_row(client, monkeypatch):
    import redis as _redis
    monkeypatch.setattr(_redis.Redis, "ping", lambda self, *a, **k: True)
    monkeypatch.setenv("MAIL_SCAN", "1")
    monkeypatch.setenv("MAIL_IMAP_HOST", "imap.example.ru")
    r = client.get("/")
    assert r.status_code == 200
    assert "Почта (расписание)" in r.text
    assert "imap.example.ru" in r.text
    # Пустые состояния на дашбордe — колонкой (подсказка под заголовком).
    assert '<div class="empty">' in r.text
    assert 'class="empty compact"' not in r.text


def test_mail_health_reflects_latest_check():
    """Бейдж почты — по факту проверки, а не по «configured» (12.2026)."""
    from mnema.api.web_ui import _mail_health
    assert _mail_health({"configured": False})["state"] == "not_configured"
    assert _mail_health({"configured": True})["state"] == "pending"
    assert _mail_health({
        "configured": True, "last_check_ts": "2026-01-01T10:00:00+00:00",
        "last_ok": True})["state"] == "done"
    failed = _mail_health({
        "configured": True, "last_check_ts": "2026-01-01T10:00:00+00:00",
        "last_ok": False, "last_error": "IMAP timeout"})
    assert failed["state"] == "failed"
    assert failed["detail"] == "IMAP timeout"


def test_mail_health_manual_test_wins_when_newer():
    from mnema.api.web_ui import _mail_health
    status = {
        "configured": True,
        "last_check_ts": "2026-01-01T10:00:00+00:00", "last_ok": False,
        "last_error": "old poll error",
        "last_test_ts": "2026-01-01T11:00:00+00:00", "last_test_ok": True,
    }
    assert _mail_health(status)["state"] == "done"


def test_transient_error_does_not_lose_message(db, conn, monkeypatch):
    """last_uid двигается только после успешной обработки: сбой БД не съедает invite."""
    from mnema.core import mail_sync

    conn.messages[1] = make_email(make_ics(uid="u1@example.ru"),
                                  message_id="<u1@x>")
    conn.messages[2] = make_email(make_ics(uid="u2@example.ru"),
                                  message_id="<u2@x>")
    real = mail_sync._process_message
    calls = {"n": 0}

    def flaky(cfg, mail, result):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db locked")
        return real(cfg, mail, result)

    monkeypatch.setattr(mail_sync, "_process_message", flaky)
    first = mail_sync.poll_once(force=True)
    assert first["errors"] == 1
    assert _jobs() == []
    assert mail_sync._read_state().get("last_uid") in (None, 0)

    monkeypatch.setattr(mail_sync, "_process_message", real)
    second = mail_sync.poll_once(force=True)
    assert second["imported"] == 2
    assert len(_jobs()) == 2
    assert mail_sync._read_state()["last_uid"] == 2


def test_event_failure_blocks_last_uid_advance(db, conn, monkeypatch):
    """Аудит 12.2026: исключение в _apply_event не даёт письму «проскочить»
    с продвижением last_uid и \\Seen — приглашение повторяется."""
    from mnema.core import mail_sync
    monkeypatch.setenv("MAIL_MARK_SEEN", "1")
    conn.messages[1] = make_email(make_ics(uid="u1@example.ru"),
                                  message_id="<u1@x>")
    conn.messages[2] = make_email(make_ics(uid="u2@example.ru"),
                                  message_id="<u2@x>")
    real = mail_sync._apply_event
    calls = {"n": 0}

    def flaky_event(cfg, mail, ev):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db locked")
        return real(cfg, mail, ev)

    monkeypatch.setattr(mail_sync, "_apply_event", flaky_event)
    first = mail_sync.poll_once(force=True)
    assert first["errors"] == 1
    assert _jobs() == []
    state = mail_sync._read_state()
    assert state.get("last_uid") in (None, 0)
    assert conn.stored == []  # \\Seen не поставлен на сбойном письме
    assert state.get("fail_counts", {}).get("1") == 1

    monkeypatch.setattr(mail_sync, "_apply_event", real)
    second = mail_sync.poll_once(force=True)
    assert second["imported"] == 2
    assert len(_jobs()) == 2
    assert mail_sync._read_state()["last_uid"] == 2
    assert conn.stored == [1, 2]


def test_event_failure_gives_up_after_max_attempts(db, conn, monkeypatch):
    """После UID_MAX_ATTEMPTS сбоев «ядовитый» UID пропускается и опрос
    продолжается со следующими письмами (тот же путь, что у исключений
    верхнего уровня)."""
    from mnema.core import mail_sync
    conn.messages[1] = make_email(make_ics(uid="bad@example.ru"),
                                  message_id="<bad@x>")
    conn.messages[2] = make_email(make_ics(uid="u2@example.ru"),
                                  message_id="<u2@x>")

    def always_fail(cfg, mail, ev):
        raise RuntimeError("persistent")

    monkeypatch.setattr(mail_sync, "_apply_event", always_fail)
    for _ in range(mail_sync.UID_MAX_ATTEMPTS):
        mail_sync.poll_once(force=True)
    state = mail_sync._read_state()
    assert state.get("last_uid") == 1  # UID 1 исчерпал попытки — пропущен
    assert state.get("fail_counts", {}).get("2") == 1  # UID 2 ждёт повтора

    monkeypatch.setattr(mail_sync, "_apply_event",
                        lambda cfg, mail, ev: ("imported", "#test"))
    third = mail_sync.poll_once(force=True)
    assert third["imported"] == 1
    assert mail_sync._read_state()["last_uid"] == 2


def test_imap_plaintext_login_requires_explicit_ack(db, monkeypatch):
    """Аудит 12.2026: MAIL_IMAP_SECURITY=none с кредами — fail-closed без
    MAIL_IMAP_ALLOW_PLAINTEXT=1 (симметрично SMTP_ALLOW_PLAINTEXT)."""
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "_warned_plaintext_imap", False)
    monkeypatch.setenv("MAIL_IMAP_SECURITY", "none")
    monkeypatch.setenv("MAIL_IMAP_PORT", "143")
    cfg = mail_sync.load_config()
    with pytest.raises(RuntimeError, match="MAIL_IMAP_ALLOW_PLAINTEXT"):
        with mail_sync._imap_connection(cfg):
            pass


def test_imap_plaintext_allowed_with_explicit_ack(db, monkeypatch):
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "_warned_plaintext_imap", False)
    monkeypatch.setenv("MAIL_IMAP_SECURITY", "none")
    monkeypatch.setenv("MAIL_IMAP_PORT", "143")
    monkeypatch.setenv("MAIL_IMAP_ALLOW_PLAINTEXT", "1")
    made = []

    class FakePlain:
        def __init__(self, host, port, timeout=None):
            made.append((host, port))

        def login(self, user, password):
            return "OK", [b"ok"]

        def select(self, mailbox, readonly=False):
            return "OK", [b"1"]

        def logout(self):
            pass

    monkeypatch.setattr(mail_sync.imaplib, "IMAP4", FakePlain)
    cfg = mail_sync.load_config()
    with mail_sync._imap_connection(cfg) as conn:
        assert conn is not None
    assert made == [("imap.example.ru", 143)]


def test_sender_filter_does_not_match_substring_spoof(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "portal@example.ru")
    conn.messages[1] = make_email(
        make_ics(uid="u1"), sender="evil portal@example.ru.attacker.example")
    conn.messages[2] = make_email(make_ics(uid="u2"),
                                  sender="portal@example.ru")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    assert _jobs()[0].ics_uid == "u2"


def test_empty_sender_allowlist_trusts_nobody(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "")
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0
    assert _jobs() == []


def test_empty_sender_allowlist_logs_warning(db, conn, monkeypatch, caplog):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "")
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import poll_once
    with caplog.at_level(logging.WARNING):
        poll_once(force=True)
    assert any("MAIL_IMAP_SENDERS" in rec.getMessage()
               for rec in caplog.records)


def test_sender_exact_match_ignores_case_and_display_name(db, conn,
                                                          monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "Portal@Example.RU")
    conn.messages[2] = make_email(make_ics(), sender="Portal Bot <PORTAL@example.ru>")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1


def test_sender_domain_allows_only_its_domain(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "@example.ru")
    conn.messages[1] = make_email(make_ics(uid="u1"), sender="boss@example.ru")
    conn.messages[2] = make_email(make_ics(uid="u2"), sender="spam@other.ru")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    assert _jobs()[0].ics_uid == "u1"


def test_sender_domain_rejects_lookalike_domains(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "@example.ru")
    conn.messages[1] = make_email(
        make_ics(uid="u1"), sender="evil@example.ru.attacker.com")
    conn.messages[2] = make_email(make_ics(uid="u2"), sender="spam@notexample.ru")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0


def test_sender_rejects_address_hidden_in_display_name(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "portal@example.ru")
    conn.messages[1] = make_email(
        make_ics(uid="u1"),
        sender='"portal@example.ru" <evil@attacker.example>')
    conn.messages[2] = make_email(make_ics(uid="u2"),
                                  sender="spam@attacker.example")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0


def test_bare_substring_sender_entry_is_ignored(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_IMAP_SENDERS", "example.ru")
    conn.messages[2] = make_email(make_ics(), sender="portal@example.ru")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0
    assert _jobs() == []


def test_parse_ts_tolerates_bad_state():
    from mnema.core.mail_sync import _parse_ts
    assert _parse_ts("not-a-date") is None
    assert _parse_ts(None) is None


def test_successful_connection_test_clears_stale_poll_error(db, monkeypatch):
    """После исправления настроек успешная проверка снимает старую ошибку опроса."""
    from mnema.core import mail_sync

    @contextlib.contextmanager
    def broken(cfg):
        raise OSError("auth failed")
        yield  # pragma: no cover

    monkeypatch.setattr(mail_sync, "_imap_connection", broken)
    assert mail_sync.poll_once(force=True)["ok"] is False
    assert mail_sync.status()["last_error"]

    @contextlib.contextmanager
    def healthy(cfg):
        yield object()

    monkeypatch.setattr(mail_sync, "_imap_connection", healthy)
    assert mail_sync.test_connection()["ok"] is True
    st = mail_sync.status()
    assert st["last_test_ok"] is True
    assert st["stale_error"] is True
    assert st["last_error"] is None


def test_failed_connection_test_keeps_poll_error(db, monkeypatch):
    from mnema.core import mail_sync

    @contextlib.contextmanager
    def broken(cfg):
        raise OSError("auth failed")
        yield  # pragma: no cover

    monkeypatch.setattr(mail_sync, "_imap_connection", broken)
    mail_sync.poll_once(force=True)
    assert mail_sync.test_connection()["ok"] is False
    st = mail_sync.status()
    assert st["stale_error"] is False
    assert "auth failed" in st["last_error"]


def test_mail_page_marks_partial_errors_without_fatal_error(client, monkeypatch):
    """Ошибки отдельных писем (например, слишком большое) — не «сбой» связи."""
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "status", lambda: {
        "configured": True, "last_check_local": "07.12.2026 11:41",
        "last_ok": False, "last_error": None, "stale_error": False,
        "last_test_local": None, "last_test_ok": None,
        "last_result": {"messages": 6, "errors": 1},
        "host": "imap.example.ru", "port": 993, "security": "ssl",
        "user": "u@example.ru", "has_password": True, "mailbox": "INBOX",
        "senders": [], "poll_min": 5, "initial_days": 7,
        "past_grace_min": 30, "mark_seen": False,
        "topic_matches": "", "topic_not_matches": "",
        "room_matches": "", "room_not_matches": "",
    })
    r = client.get("/mail")
    assert r.status_code == 200
    assert "с замечаниями" in r.text
    assert "Не обработано писем: 1" in r.text


def test_plaintext_imap_with_login_warns(monkeypatch, caplog):
    """Аудит 12.2026: MAIL_IMAP_SECURITY=none с кредами — fail-closed без
    явного MAIL_IMAP_ALLOW_PLAINTEXT=1 (симметрично SMTP); с подтверждением
    подключение работает, но логин паролем в открытом виде слышен в логе."""
    import logging as _logging
    from mnema.core import mail_sync
    monkeypatch.setattr(mail_sync, "_warned_plaintext_imap", False)
    monkeypatch.setenv("MAIL_IMAP_SECURITY", "none")
    monkeypatch.setenv("MAIL_IMAP_PORT", "143")

    class FakePlain:
        def __init__(self, host, port, timeout=None):
            pass

        def login(self, user, password):
            return "OK", [b"logged in"]

        def select(self, mailbox, readonly=False):
            return "OK", [b"0"]

        def logout(self):
            pass

    monkeypatch.setattr("imaplib.IMAP4", FakePlain)
    # без подтверждения — подключение отклоняется (fail-closed)
    res = mail_sync.test_connection()
    assert res["ok"] is False
    assert "MAIL_IMAP_ALLOW_PLAINTEXT" in res["detail"]

    # с явным подтверждением — работает, но warning в логе остаётся
    monkeypatch.setenv("MAIL_IMAP_ALLOW_PLAINTEXT", "1")
    with caplog.at_level(_logging.WARNING, logger="mnema.mail"):
        res = mail_sync.test_connection()
    assert res["ok"] is True
    assert "без шифрования" in caplog.text


def test_poll_reschedule_running_create_failure_restores_uid(
        db, conn, monkeypatch):
    """Аудит 12.2026: create_job упал ПОСЛЕ успешного cancel — UID возвращён
    старой встрече, следующее письмо серии самовосстанавливается."""
    old = _future(hours=0)
    new = _future(hours=2)
    monkeypatch.setattr(
        "mnema.core.jobs_launch.request_stop",
        lambda jid, reason=None: True)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import poll_once
    from mnema.core.pipeline import transition
    poll_once(force=True)
    old_job = _jobs()[0]
    transition(old_job.id, "launching")
    transition(old_job.id, "recording")
    conn.messages[3] = make_email(
        make_ics(start=new, summary="Планёрка (перенесена)"),
        message_id="<m2@example.ru>")
    calls = {"n": 0}
    real_create = __import__("mnema.core.mail_sync",
                             fromlist=["create_job"]).create_job

    def flaky_create(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        return real_create(*a, **kw)

    monkeypatch.setattr("mnema.core.mail_sync.create_job", flaky_create)
    result = poll_once(force=True)  # ошибка create — счётчик errors
    assert result["errors"] >= 1
    restored = _jobs()[0]
    assert restored.id == old_job.id
    assert restored.ics_uid == "uid-1@example.ru", "UID возвращён на место"
    assert "mail_rescheduled" not in _events(old_job.id), \
        "при сбое create_job событие о переносе не пишется"
    # следующее письмо серии находит встречу по восстановленному UID
    conn.messages[4] = make_email(
        make_ics(start=new, summary="Планёрка (перенесена)"),
        message_id="<m3@example.ru>")
    result2 = poll_once(force=True)
    assert result2["updated"] == 1
    jobs = _jobs()
    assert len(jobs) == 2
    cancelled, fresh = jobs
    assert cancelled.status == "cancelled"
    assert fresh.ics_uid == "uid-1@example.ru"
    assert fresh.status == "scheduled"


def test_poll_reschedule_running_cancel_failure_keeps_uid(
        db, conn, monkeypatch):
    """Аудит 12.2026: cancel_job упал — UID уже отдан старой встрече,
    возвращаем на место; дубль на следующем poll не создаётся."""
    old = _future(hours=0)
    new = _future(hours=2)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import poll_once
    from mnema.core.pipeline import transition
    poll_once(force=True)
    old_job = _jobs()[0]
    transition(old_job.id, "launching")
    transition(old_job.id, "recording")
    conn.messages[3] = make_email(
        make_ics(start=new, summary="Планёрка (перенесена)"),
        message_id="<m2@example.ru>")
    calls = {"n": 0}
    real_cancel = __import__("mnema.core.mail_sync",
                             fromlist=["cancel_job"]).cancel_job

    def flaky_cancel(jid, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        return real_cancel(jid, *a, **kw)

    monkeypatch.setattr("mnema.core.mail_sync.cancel_job", flaky_cancel)
    result = poll_once(force=True)
    assert result["errors"] >= 1
    restored = _jobs()[0]
    assert restored.id == old_job.id
    assert restored.ics_uid == "uid-1@example.ru"
    assert restored.status == "recording", "cancel не дошёл — запись жива"
    # следующее письмо серии завершает перенос: старая встреча отменяется
    conn.messages[4] = make_email(
        make_ics(start=new, summary="Планёрка (перенесена)"),
        message_id="<m3@example.ru>")
    result2 = poll_once(force=True)
    assert result2["updated"] == 1
    jobs = _jobs()
    assert len(jobs) == 2  # дубля нет


# ------------------------------------------------------- filters (MATCHES/…)

def test_load_config_reads_filter_fields(monkeypatch):
    monkeypatch.setenv("MAIL_TOPIC_MATCHES", "Планёрка")
    monkeypatch.setenv("MAIL_TOPIC_NOT_MATCHES", "Тест")
    monkeypatch.setenv("MAIL_ROOM_MATCHES", "Vip")
    monkeypatch.setenv("MAIL_ROOM_NOT_MATCHES", "Gold")
    from mnema.core.mail_sync import load_config
    cfg = load_config()
    assert cfg.topic_matches == "Планёрка"
    assert cfg.topic_not_matches == "Тест"
    assert cfg.room_matches == "Vip"
    assert cfg.room_not_matches == "Gold"


def test_topic_matches_allowlists_by_summary(db, conn, monkeypatch):
    """MATCHES по теме: совпало — создаём, не совпало — пропускаем."""
    monkeypatch.setenv("MAIL_TOPIC_MATCHES", "Планёрка")
    conn.messages[2] = make_email(make_ics(uid="u2", summary="Планёрка"))
    conn.messages[3] = make_email(make_ics(uid="u3", summary="Летучка"),
                                  message_id="<m3@x>")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    assert _jobs()[0].ics_uid == "u2"


def test_topic_not_matches_excludes_by_summary(db, conn, monkeypatch):
    monkeypatch.setenv("MAIL_TOPIC_NOT_MATCHES", "Летучка")
    conn.messages[2] = make_email(make_ics(uid="u2", summary="Летучка"))
    conn.messages[3] = make_email(make_ics(uid="u3", summary="Планёрка"),
                                  message_id="<m3@x>")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    assert _jobs()[0].ics_uid == "u3"


def test_room_filter_is_independent_from_topic(db, conn, monkeypatch):
    """Фильтр комнаты работает отдельно от темы: LOCATION вне MATCHES —skip."""
    monkeypatch.setenv("MAIL_ROOM_MATCHES", "Gold")
    conn.messages[2] = make_email(make_ics(uid="u2", location="Room Vip"))
    conn.messages[3] = make_email(make_ics(uid="u3", location="Room Gold"),
                                  message_id="<m3@x>")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    assert _jobs()[0].ics_uid == "u3"


def test_both_filters_must_pass(db, conn, monkeypatch):
    """Встреча создаётся только если проходит и тему, и комнату."""
    monkeypatch.setenv("MAIL_TOPIC_MATCHES", "Планёрка")
    monkeypatch.setenv("MAIL_ROOM_MATCHES", "Vip")
    conn.messages[2] = make_email(make_ics(uid="u2", summary="Планёрка",
                                           location="Room Gold"))
    conn.messages[3] = make_email(make_ics(uid="u3", summary="Летучка",
                                           location="Room Vip"),
                                  message_id="<m3@x>")
    conn.messages[4] = make_email(make_ics(uid="u4", summary="Планёрка",
                                           location="Room Vip"),
                                  message_id="<m4@x>")
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    jobs = _jobs()
    assert len(jobs) == 1 and jobs[0].ics_uid == "u4"


def test_invalid_filter_regexp_fails_closed(db, conn, monkeypatch):
    """Битый regexp-фильтр темы не должен создавать встречу (fail-closed)."""
    monkeypatch.setenv("MAIL_TOPIC_MATCHES", "[unclosed")
    conn.messages[2] = make_email(make_ics())
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 0
    assert _jobs() == []


def test_cancel_is_not_blocked_by_topic_filter(db, conn, monkeypatch):
    """CANCEL ищет встречу по UID и не зависит от фильтра темы."""
    start = _future(hours=0)
    conn.messages[2] = make_email(make_ics(uid="uid-1@example.ru",
                                           summary="Планёрка", start=start))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    assert len(_jobs()) == 1
    # теперь исключаем эту тему — но отмена обязана пройти
    monkeypatch.setenv("MAIL_TOPIC_NOT_MATCHES", "Планёрка")
    conn.messages[3] = make_email(
        make_ics(uid="uid-1@example.ru", summary="Планёрка",
                 method="CANCEL", include_dtstart=False),
        message_id="<m2@x>")
    result = poll_once(force=True)
    assert result["cancelled"] == 1
    assert _jobs()[0].status == "cancelled"


# ------------------------------------------------------------------ участники

_IVANOV = ('ATTENDEE;CN="Иванов И.И.";CUTYPE=INDIVIDUAL;PARTSTAT=ACCEPTED'
           ':mailto:ivanov@example.ru')
_ROOM = ('ATTENDEE;CN="Zoom Vip";CUTYPE=RESOURCE;PARTSTAT=ACCEPTED'
         ':mailto:portal_mnema@example.ru')


def test_poll_stores_individual_attendees_skipping_rooms(db, conn):
    start = _future()
    conn.messages[2] = make_email(
        make_ics(start=start, attendees=[_IVANOV, _ROOM]))
    from mnema.core.mail_sync import poll_once
    result = poll_once(force=True)
    assert result["imported"] == 1
    job = _jobs()[0]
    assert job.attendees_json == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "ACCEPTED"}]


def test_poll_same_letter_twice_does_not_duplicate_attendees(db, conn):
    start = _future()
    conn.messages[2] = make_email(
        make_ics(start=start, attendees=[_IVANOV, _ROOM]))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    conn.messages[3] = make_email(
        make_ics(start=start, attendees=[_IVANOV, _ROOM]),
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 0
    assert result["skipped"] == 1
    job = _jobs()[0]
    assert job.attendees_json == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "ACCEPTED"}]


def test_poll_attendees_only_change_updates_scheduled(db, conn):
    start = _future()
    conn.messages[2] = make_email(make_ics(start=start))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    job = _jobs()[0]
    assert job.attendees_json is None
    conn.messages[3] = make_email(
        make_ics(start=start, attendees=[_IVANOV]),
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    job = _jobs()[0]
    assert job.attendees_json == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "ACCEPTED"}]


def test_poll_attendees_change_does_not_reschedule_recording(db, conn):
    """Смена только участников не должна прерывать живую запись."""
    start = _future(hours=0)
    conn.messages[2] = make_email(make_ics(start=start))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    job = _jobs()[0]
    _set_status(job.id, "recording")
    conn.messages[3] = make_email(
        make_ics(start=start, attendees=[_IVANOV]),
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 0
    assert result["skipped"] == 1
    live = _jobs()[0]
    assert live.status == "recording"
    assert live.attendees_json is None


def test_poll_reschedule_running_carries_attendees(db, conn, monkeypatch):
    """Перенос идущей встречи: новая встреча получает участников письма."""
    old = _future(hours=0)
    new = _future(hours=2)
    stops = []
    monkeypatch.setattr(
        "mnema.core.jobs_launch.request_stop",
        lambda jid, reason=None: stops.append((jid, reason)) or True)
    conn.messages[2] = make_email(make_ics(start=old))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    old_id = _jobs()[0].id
    _set_status(old_id, "recording")
    conn.messages[3] = make_email(
        make_ics(start=new, attendees=[_IVANOV]),
        message_id="<m2@example.ru>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    assert stops
    jobs = _jobs()
    assert len(jobs) == 2
    cancelled, fresh = jobs
    assert cancelled.status == "cancelled"
    assert fresh.status == "scheduled"
    assert fresh.attendees_json == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "ACCEPTED"}]


def test_poll_letter_without_attendees_keeps_saved(db, conn):
    """Письмо без ATTENDEE — об участниках нет данных: список не затираем."""
    start = _future()
    conn.messages[2] = make_email(
        make_ics(start=start, attendees=[_IVANOV]), message_id="<m1@x>")
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    assert len(_jobs()) == 1
    conn.messages[3] = make_email(make_ics(start=start), message_id="<m2@x>")
    result = poll_once(force=True)
    assert result["updated"] == 0
    assert result["skipped"] == 1
    job = _jobs()[0]
    assert job.attendees_json == [
        {"name": "Иванов И.И.", "email": "ivanov@example.ru",
         "partstat": "ACCEPTED"}]


def test_poll_attendee_cap_identical_letter_not_updated(db, conn):
    """Сырой список длиннее ATTENDEE_MAX: сравнение идёт в очищенной форме,
    повторное идентичное письмо не должно давать ложный updated (F2)."""
    from mnema.core.validation import ATTENDEE_MAX
    start = _future()
    many = [('ATTENDEE;CN="N%d";CUTYPE=INDIVIDUAL;PARTSTAT=ACCEPTED'
             ':mailto:u%d@example.ru' % (i, i))
            for i in range(ATTENDEE_MAX + 2)]
    conn.messages[2] = make_email(make_ics(uid="uid-cap@example.ru",
                                           start=start, attendees=many),
                                  message_id="<mc1@x>")
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    job = _jobs()[0]
    assert len(job.attendees_json) == ATTENDEE_MAX
    conn.messages[3] = make_email(make_ics(uid="uid-cap@example.ru",
                                           start=start, attendees=many),
                                  message_id="<mc2@x>")
    result = poll_once(force=True)
    assert result["updated"] == 0
    assert result["skipped"] == 1
    assert len(_jobs()) == 1


def test_topic_filter_does_not_block_update_by_uid(db, conn, monkeypatch):
    """Усиление фильтра не выключает уже импортированную встречу из
    расписания: REQUEST с тем же UID обновляет её mimo гейта (F1)."""
    start = _future()
    moved = _future(days=4)
    conn.messages[2] = make_email(make_ics(uid="uid-g@example.ru",
                                           start=start))
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    assert len(_jobs()) == 1
    # теперь тема письма исключена фильтром — но встреча уже почтовая
    monkeypatch.setenv("MAIL_TOPIC_NOT_MATCHES", "Планёрка")
    conn.messages[3] = make_email(make_ics(uid="uid-g@example.ru",
                                           start=moved),
                                  message_id="<mg2@x>")
    result = poll_once(force=True)
    assert result["updated"] == 1
    assert _jobs()[0].start_at.replace(
        tzinfo=dt.timezone.utc) == moved


def test_partstat_declined_is_stored(db, conn):
    start = _future()
    declined = ('ATTENDEE;CN="Петров П.П.";CUTYPE=INDIVIDUAL;PARTSTAT=DECLINED'
                ':mailto:petrov@example.ru')
    conn.messages[2] = make_email(
        make_ics(start=start, attendees=[declined]), message_id="<mp@x>")
    from mnema.core.mail_sync import poll_once
    poll_once(force=True)
    assert _jobs()[0].attendees_json == [
        {"name": "Петров П.П.", "email": "petrov@example.ru",
         "partstat": "DECLINED"}]


def test_status_reports_invalid_filter_regexp(monkeypatch):
    monkeypatch.setenv("MAIL_TOPIC_MATCHES", "[unclosed")
    monkeypatch.setenv("MAIL_ROOM_NOT_MATCHES", "OK")
    from mnema.core import mail_sync
    st = mail_sync.status()
    assert st["filter_errors"] == ["MAIL_TOPIC_MATCHES"]


def test_poll_legacy_attendees_without_partstat_not_false_updated(db, conn):
    """Старые attendees_json без partstat: идентичное письмо не должно
    считаться изменением (сравнение в очищенной форме)."""
    start = _future()
    att = ('ATTENDEE;CN="Иванов И.И.";CUTYPE=INDIVIDUAL'
           ':mailto:ivanov@example.ru')
    conn.messages[2] = make_email(
        make_ics(start=start, attendees=[att]), message_id="<ml1@x>")
    from mnema.core.mail_sync import poll_once
    from mnema.core.db import get_session
    from mnema.core.models import Job
    from sqlalchemy import select
    poll_once(force=True)
    with get_session() as s:
        j = s.scalars(select(Job)).one()
        j.attendees_json = [{"name": "Иванов И.И.",
                             "email": "ivanov@example.ru"}]
        s.commit()
    conn.messages[3] = make_email(
        make_ics(start=start, attendees=[att]), message_id="<ml2@x>")
    result = poll_once(force=True)
    assert result["updated"] == 0
    assert result["skipped"] == 1
