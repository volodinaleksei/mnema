"""Тесты исправления находок аудита (P1-1, P1-3, P1-4, P2-6, P2-8, P2-13, P3-17,
P3-18).

Каждый тест закрепляет конкретную находку из списка «Регресс 18 находок».
Redis в тестах недоступен (REDIS_URL на заведомо пустом 6399), где надо — monkeypatch.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine, select

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-audit")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-audit")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-audit.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def db(tmp_path, monkeypatch):
    import mnema.core.models  # noqa: F401 — модели ДО create_all
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    return engine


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
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _mkjob(status="scheduled"):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic="t", status=status)
        s.add(j)
        s.commit()
        return j.id


# ---------------------------------------------------------- P2-8: гонка /finished
def test_transition_to_same_status_is_race_not_valueerror(db):
    # два /finished: второй видит уже «processing» — это TransitionRace
    # (ответ 'already'), а не ValueError/500
    from mnema.core.pipeline import TransitionRace, transition
    jid = _mkjob("recording")
    transition(jid, "processing")
    with pytest.raises(TransitionRace):
        transition(jid, "processing")


def test_transition_invalid_still_valueerror(db):
    # реально невалидный переход — как раньше ValueError (409 в api)
    from mnema.core.pipeline import transition
    jid = _mkjob("scheduled")
    with pytest.raises(ValueError):
        transition(jid, "done")


def test_finished_parallel_cancel_returns_already_not_500(client, monkeypatch):
    # между чтением статуса (recording) и transition параллельный cancel
    # закоммитил свой переход: наш стал недопустимым (ValueError) —
    # ответ 'already', а не 500 (retry web-bot не должен падать)
    jid = _mkjob("recording")
    import mnema.api.jobs as jobs_routes

    def _race(*a, **kw):
        raise ValueError("Недопустимый переход статуса: cancelled -> processing")

    # split по доменам (аудит 12.2026): finished живёт в mnema.api.jobs
    monkeypatch.setattr(jobs_routes, "transition", _race)
    r = client.post(f"/api/jobs/{jid}/finished", json={})
    assert r.status_code == 200
    assert r.json().get("already") is True


# ------------------------------------------------------- P3-18: fallback команд
def test_request_stop_writes_pending_command_when_redis_down(db, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    from mnema.core import jobs_launch
    assert jobs_launch.request_stop(1, "test") is False
    from mnema.core.db import get_session
    from mnema.core.models import PendingCommand
    with get_session() as s:
        rows = s.scalars(select(PendingCommand)).all()
    assert len(rows) == 1
    assert rows[0].cmd == "stop" and rows[0].job_id == 1


def test_drain_pending_commands_pushes_when_redis_up(db, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6399/0")
    jid = _mkjob("recording")
    from mnema.core import jobs_launch

    pushed = []

    class FakeRedis:
        @classmethod
        def from_url(cls, url, **kwargs):
            return cls()

        def ping(self):
            return True

        def lpush(self, key, payload):
            pushed.append(key)
            return 1
    monkeypatch.setattr("redis.Redis", FakeRedis)
    jobs_launch._fallback_command("stop", jid, "raz")
    n = jobs_launch.drain_pending_commands()
    assert n == 1
    assert pushed == [jobs_launch.STOP_QUEUE_KEY]
    from mnema.core.db import get_session
    from mnema.core.models import PendingCommand
    with get_session() as s:
        pc = s.scalars(select(PendingCommand)).first()
    assert pc.status == "pushed" and pc.attempts == 1


def test_drain_expires_commands_for_terminal_jobs(db, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6399/0")
    from mnema.core import jobs_launch
    jid = _mkjob("done")
    jobs_launch._fallback_command("stop", jid, None)
    assert jobs_launch.drain_pending_commands() == 0
    from mnema.core.db import get_session
    from mnema.core.models import PendingCommand
    with get_session() as s:
        pc = s.scalars(select(PendingCommand)).first()
    assert pc.status == "expired"


def test_fallback_dedupes_pending_commands(db, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    from mnema.core import jobs_launch
    jobs_launch._fallback_command("stop", 1, None)
    jobs_launch._fallback_command("stop", 1, None)
    from mnema.core.db import get_session
    from mnema.core.models import PendingCommand
    with get_session() as s:
        assert len(s.scalars(select(PendingCommand)).all()) == 1


# --------------------------------------------------------- P3-17: dedup import_ics
def _ics(uid: str) -> str:
    return ("BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
            f"UID:{uid}\nSUMMARY:T\n"
            "DTSTART:20261113T140000Z\nDTEND:20261113T150000Z\n"
            "DESCRIPTION:https://zoom.us/j/1234567890\n"
            "END:VEVENT\nEND:VCALENDAR")


def test_import_ics_dedupes_by_uid(db, monkeypatch):
    monkeypatch.setattr("mnema.core.scheduler.schedule_job_for", lambda jid: None)
    from mnema.core.scheduler import import_ics
    assert import_ics(_ics("uid-1@host")) == 1
    assert import_ics(_ics("uid-1@host")) == 0  # dedup
    assert import_ics(_ics("uid-2@host")) == 1


# ------------------------------------------------------------- P2-6: retention
def test_retention_purge_removes_old_terminal_jobs(db, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=400)
    with get_session() as s:
        j = Job(topic="staryy", status="done", created_ts=old)
        s.add(j)
        s.commit()
        s.add(SessionEvent(job_id=j.id, event="created", ts=old))
        s.commit()
        jid = j.id
    monkeypatch.setenv("RETENTION_DAYS", "180")
    from mnema.core.pipeline import retention_purge
    assert retention_purge() == 1
    with get_session() as s:
        assert s.get(Job, jid) is None


def test_retention_keeps_recent_and_active(db, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    recent = dt.datetime.now(dt.timezone.utc)
    old = recent - dt.timedelta(days=400)
    with get_session() as s:
        j1 = Job(topic="recent", status="done", created_ts=recent)
        j2 = Job(topic="active", status="recording", created_ts=old)
        s.add_all([j1, j2])
        s.commit()
    monkeypatch.setenv("RETENTION_DAYS", "180")
    from mnema.core.pipeline import retention_purge
    assert retention_purge() == 0


def test_retention_disabled_when_zero(db):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=900)
    _ = Job.__table__
    with get_session() as s:
        s.add(Job(topic="drevniy", status="done", created_ts=old))
        s.commit()
    import os as _os
    _os.environ["RETENTION_DAYS"] = "0"
    try:
        from mnema.core.pipeline import retention_purge
        assert retention_purge() == 0
    finally:
        _os.environ["RETENTION_DAYS"] = "180"


def test_retention_skips_parents_with_children(db, monkeypatch):
    # родитель со хранимым ребёнком split не удаляется (FK whole);
    # ребёнок-старше — да.
    from mnema.core.db import get_session
    from mnema.core.models import Job
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=400)
    with get_session() as s:
        parent = Job(topic="rodite", status="done", created_ts=old)
        s.add(parent)
        s.flush()
        child = Job(topic="rebenok", status="done", created_ts=old,
                    parent_job_id=parent.id)
        s.add(child)
        s.commit()
        pid, cid = parent.id, child.id
    monkeypatch.setenv("RETENTION_DAYS", "180")
    from mnema.core.pipeline import retention_purge
    assert retention_purge() == 1  # ребёнок удалён, родитель пропущен
    with get_session() as s:
        assert s.get(Job, pid) is not None
        assert s.get(Job, cid) is None


# ------------------------------------------------------------ P2-13: TTL кеш
def test_queue_cache_expires_after_ttl(monkeypatch):
    from redis import Redis
    from mnema.core import queue as q
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    q.reset_queue_cache()
    monkeypatch.setattr(q, "_queues_ttl", lambda: 0.05)
    # фейковые часы вместо time.sleep(0.08): на загруженной машине реальный
    # sleep давал reconnect раньше/позже TTL (аудит 12.2026)
    class _FakeClock:
        t = 1000.0
        def monotonic(self):
            return self.t
    clock = _FakeClock()
    monkeypatch.setattr(q, "time", clock)
    calls = {"n": 0}
    orig_from_url = Redis.from_url

    def spy_from_url(*a, **k):
        calls["n"] += 1
        return orig_from_url(*a, **k)

    monkeypatch.setattr(Redis, "from_url",
                        classmethod(lambda cls, *a, **k: spy_from_url(*a, **k)))
    assert q.get_queue("asr")[1] == "direct"
    assert calls["n"] == 1
    # до истечения TTL — из кеша, без новой попытки подключения
    clock.t += 0.01
    assert q.get_queue("asr")[1] == "direct"
    assert calls["n"] == 1
    # после TTL — попытка подключения заново (кеш не вечный)
    clock.t += 0.1
    assert q.get_queue("asr")[1] == "direct"
    assert calls["n"] == 2
    # при ttl=0 запись живёт вечно: подключения больше не нужны
    monkeypatch.setattr(q, "_queues_ttl", lambda: 0)
    assert q.get_queue("asr")[1] == "direct"
    assert calls["n"] == 2


def test_queue_cache_zero_ttl_keeps_entry(monkeypatch):
    from mnema.core import queue as q
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    q.reset_queue_cache()
    monkeypatch.setattr(q, "_queues_ttl", lambda: 0)
    first = q.get_queue("asr")
    second = q.get_queue("asr")
    assert second is first  # при ttl=0 второй вызов берётся из кеша без подключения


# --------------------------------------------------------------- P1-1: sweeper
def test_sweeper_noop_without_jobs_and_without_redis(db, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    from mnema.core.pipeline import stalled_processing_watch
    assert stalled_processing_watch() == {"requeued_failed": 0,
                                          "requeued_full": 0, "failed": 0}


def test_sweeper_skips_fresh_processing(db, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    jid = _mkjob("processing")
    from mnema.core.pipeline import stalled_processing_watch
    out = stalled_processing_watch()
    assert out["failed"] == 0
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        assert s.get(Job, jid).status == "processing"


def test_sweeper_fails_job_after_max_requeues(db, monkeypatch):
    # redis есть (fake), но конвейер пуст; stale-достаточно
    monkeypatch.setenv("PROCESSING_STALL_MIN", "0")
    monkeypatch.setenv("PROCESSING_MAX_REQUEUES", "2")
    from mnema.core import queue as q
    q.reset_queue_cache()
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent

    class FakeQueue:
        def get_job_ids(self):
            return []

    class FakeConn:
        pass

    monkeypatch.setattr("mnema.core.pipeline._rq_connection", lambda: FakeConn())
    monkeypatch.setattr("mnema.core.pipeline._job_task_running",
                        lambda r, jid: False)
    monkeypatch.setattr("mnema.core.pipeline._requeue_failed", lambda r, jid: 0)
    monkeypatch.setattr(q, "get_queue", lambda name: (None, "rq"))
    monkeypatch.setattr(q, "enqueue_job", lambda *a, **k: None)
    jid = _mkjob("processing")
    with get_session() as s:
        for i in range(2):  # 2 sweep'а уже было
            s.add(SessionEvent(job_id=jid, event="processing_requeued_full",
                               detail="x", ts=dt.datetime.now(dt.timezone.utc)))
        s.commit()
    from mnema.core.pipeline import stalled_processing_watch
    out = stalled_processing_watch()
    assert out["failed"] == 1
    with get_session() as s:
        j = s.get(Job, jid)
        assert j.status == "failed"
        assert j.fail_reason == "stalled_processing"


def test_sweeper_requeues_full_when_conveyor_empty(db, monkeypatch):
    monkeypatch.setenv("PROCESSING_STALL_MIN", "0")
    monkeypatch.setenv("PROCESSING_MAX_REQUEUES", "5")
    from mnema.core import queue as q
    enq = []
    monkeypatch.setattr("mnema.core.pipeline._rq_connection", lambda: object())
    monkeypatch.setattr("mnema.core.pipeline._job_task_running",
                        lambda r, jid: False)
    monkeypatch.setattr("mnema.core.pipeline._requeue_failed", lambda r, jid: 0)
    monkeypatch.setattr(q, "get_queue", lambda name: (None, "rq"))
    # фикс 12.2026: watch засчитывает sweep только при успешном enqueue
    # (ненулевой возврат RQ-задачи) — фейк возвращает «задачу»
    monkeypatch.setattr(q, "enqueue_job",
                        lambda queue, fn, jid, **k: (enq.append((queue, fn, jid)),
                                                     "fake-rq-job")[1])
    jid = _mkjob("processing")
    from mnema.core.pipeline import stalled_processing_watch
    out = stalled_processing_watch()
    assert out["requeued_full"] == 1
    assert enq and enq[0][0] == "prep"  # P3-15: вход в prep-очередь


def test_sweeper_full_requeue_not_counted_when_redis_blip(db, monkeypatch):
    """Фикс 12.2026: enqueue_job вернул None (redis моргнул) — задача НЕ
    поставлена, sweep не засчитывается и событие не пишется: иначе 3 фантомных
    прохода молча роняли живой job в failed(stalled_processing)."""
    monkeypatch.setenv("PROCESSING_STALL_MIN", "0")
    monkeypatch.setenv("PROCESSING_MAX_REQUEUES", "3")
    from mnema.core import queue as q
    from mnema.core.models import SessionEvent
    monkeypatch.setattr("mnema.core.pipeline._rq_connection", lambda: object())
    monkeypatch.setattr("mnema.core.pipeline._job_task_running",
                        lambda r, jid: False)
    monkeypatch.setattr("mnema.core.pipeline._requeue_failed", lambda r, jid: 0)
    monkeypatch.setattr(q, "get_queue", lambda name: (None, "rq"))
    monkeypatch.setattr(q, "enqueue_job", lambda *a, **k: None)
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent
    jid = _mkjob("processing")
    from mnema.core.pipeline import stalled_processing_watch
    out = stalled_processing_watch()
    assert out["requeued_full"] == 0
    assert out["failed"] == 0
    with get_session() as s:
        evs = s.scalars(select(SessionEvent).where(
            SessionEvent.job_id == jid)).all()
        assert all(e.event not in ("processing_requeued_full",
                                   "processing_swept_out") for e in evs)
        assert s.get(Job, jid).status == "processing"


# ----------------------------------------------------- P1-3: retry launch push
def test_schedule_job_for_push_retry_on_redis_down(db, monkeypatch):
    # P1-3: при наступлении времени push не теряется при redis-blip,
    # а пересоздаётся с retry-через-60s
    from mnema.core import jobs_launch
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    added: list[dict] = []

    class FakeScheduler:
        def add_job(self, fn, trigger=None, run_date=None, id=None,
                    replace_existing=False, kwargs=None):
            added.append({"id": id, "kwargs": kwargs, "fn": fn})
    monkeypatch.setattr("mnema.core.scheduler.get_scheduler", lambda: FakeScheduler())
    jid = _mkjob("scheduled")
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)
    assert jobs_launch.enqueue_launch(jid, future) is True
    assert any(i["id"] == f"launch:{jid}" for i in added)
    # эмулируем срабатывание APScheduler: вызываем поставленную fn с её kwargs
    item = next(i for i in added if i["id"] == f"launch:{jid}")
    item["fn"](**item["kwargs"])
    # redis низ — вместо пропуска задача перезадана с retry-kwargs
    retries = [i for i in added if i["id"] == f"launch:{jid}:retry"]
    assert len(retries) == 1
    assert retries[0]["kwargs"]["remaining"] == 29


def test_schedule_job_for_past_direct_push_failure_no_raise(db, monkeypatch):
    # просроченный start + redis низу — не падает (возврат False)
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    from mnema.core import jobs_launch
    jid = _mkjob("scheduled")
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
    assert jobs_launch.enqueue_launch(jid, past) is False


def test_push_launch_fallback_after_retries_exhausted(db, monkeypatch):
    # P1-3: после исчерпания попыток — не тихий loss, а fallback в БД
    from mnema.core import jobs_launch
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    jid = _mkjob("scheduled")
    jobs_launch._push_launch(jid, dt.datetime.now(dt.timezone.utc), 1)
    from mnema.core.db import get_session
    from mnema.core.models import PendingCommand
    with get_session() as s:
        pcs = s.scalars(select(PendingCommand)).all()
    assert len(pcs) == 1 and pcs[0].cmd == "launch" and pcs[0].job_id == jid


def test_drain_delivers_launch_command_when_redis_up(db, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6399/0")
    from mnema.core import jobs_launch
    pushed = []

    class FakeRedis:
        @classmethod
        def from_url(cls, url, **kwargs):
            return cls()

        def ping(self):
            return True

        def lpush(self, key, payload):
            pushed.append(key)
            return 1
    monkeypatch.setattr("redis.Redis", FakeRedis)
    jid = _mkjob("scheduled")
    jobs_launch._fallback_command("launch", jid, None)
    assert jobs_launch.drain_pending_commands() == 1
    assert pushed == [jobs_launch.LAUNCH_QUEUE_KEY]


def test_push_launch_retries_via_scheduler_on_blip(db, monkeypatch):
    from mnema.core import jobs_launch
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    added: list[dict] = []

    class FakeScheduler:
        def add_job(self, fn, trigger=None, run_date=None, id=None,
                    replace_existing=False, kwargs=None):
            added.append({"id": id, "kwargs": kwargs})
    monkeypatch.setattr("mnema.core.scheduler.get_scheduler", lambda: FakeScheduler())
    jid = _mkjob("scheduled")
    jobs_launch._push_launch(jid, dt.datetime.now(dt.timezone.utc), 5)
    assert added and added[0]["id"] == f"launch:{jid}:retry"
    assert added[0]["kwargs"]["remaining"] == 4


# ---------------------------------------------------------------- P1-4: auth
def test_auth_disabled_by_default(client):
    r = client.get("/api/jobs")
    assert r.status_code == 200


def test_auth_required_when_token_set(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit")
    r = client.get("/api/jobs")
    assert r.status_code == 401
    r2 = client.get("/api/jobs", headers={"X-API-Key": "wrong"})
    assert r2.status_code == 401
    r3 = client.get("/api/jobs", headers={"X-API-Key": "sekrit"})
    assert r3.status_code == 200
    r4 = client.get("/api/jobs", headers={"Authorization": "Bearer sekrit"})
    assert r4.status_code == 200


def test_auth_health_exempt(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit")
    import redis as _redis
    monkeypatch.setattr(_redis.Redis, "ping", lambda self, *a, **k: True)
    assert client.get("/health").status_code == 200


def test_auth_login_sets_session_cookie(client, monkeypatch):
    """Вход логин+пароль ставит cookie mnema_session (случайный токен, НЕ
    API_TOKEN) и даёт доступ; неверный пароль — 401."""
    monkeypatch.setenv("API_TOKEN", "sekrit")
    from mnema.core import auth_service
    auth_service.create_user("boss", "correct-passphrase-1", "admin")
    r = client.post("/auth/login",
                    data={"username": "boss", "password": "correct-passphrase-1"},
                    headers={"Origin": "http://testserver"},
                    follow_redirects=False)
    assert r.status_code == 302
    cookie = r.headers.get("set-cookie", "")
    assert "mnema_session=" in cookie
    assert "sekrit" not in cookie  # сам токен в браузер больше не едет
    r2 = client.post("/auth/login", data={"username": "boss", "password": "bad"},
                     headers={"Origin": "http://testserver"})
    assert r2.status_code == 401
    r3 = client.post("/auth/login", data={"username": "nobody",
                                          "password": "correct-passphrase-1"},
                     headers={"Origin": "http://testserver"})
    assert r3.status_code == 401


def test_auth_login_ignores_token_in_query(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit")
    r = client.get("/auth/login?token=sekrit", follow_redirects=False)
    assert r.status_code == 200
    assert "mnema_session" not in r.headers.get("set-cookie", "")
    assert r.headers.get("cache-control") == "no-store"
    # same-origin: при no-referrer Chromium шлёт Origin: null на form POST,
    # и вход возвращает 403 CSRF: чужой origin
    assert r.headers.get("referrer-policy") == "same-origin"


def test_auth_cookie_secure_only_on_https(client, monkeypatch):
    # http (dev/доверенная сеть) — без Secure (иначе вход не работает вообще);
    # https (TLS reverse-proxy) — cookie не утекает в plaintext
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    monkeypatch.setenv("API_TOKEN", "sekrit")
    from mnema.core import auth_service
    auth_service.create_user("boss", "correct-passphrase-1", "admin")
    r_http = client.post("/auth/login",
                         data={"username": "boss", "password": "correct-passphrase-1"},
                         headers={"Origin": "http://testserver"},
                         follow_redirects=False)
    assert "secure" not in r_http.headers.get("set-cookie", "").lower()
    https_client = TestClient(app, base_url="https://testserver")
    r_https = https_client.post("/auth/login",
                                data={"username": "boss",
                                      "password": "correct-passphrase-1"},
                                headers={"Origin": "https://testserver"},
                                follow_redirects=False)
    assert "secure" in r_https.headers.get("set-cookie", "").lower()


def test_web_redirects_to_login_when_token_set(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "sekrit")
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert "/auth/login" in r.headers.get("location", "")


def test_confirm_end_exempt_with_own_token(client, monkeypatch):
    # самодостаточный уникальный token — не открываем периметр, но и не лоним
    monkeypatch.setenv("API_TOKEN", "sekrit")
    r = client.get("/confirm-end/nonexistent-token")
    # не 401 (изъято из периметра); например 404/410/302 — не вход
    assert r.status_code != 401


# -------------------------------------------------- P2-11: reserve free-space
def test_check_free_space_uses_concurrent_reserve(monkeypatch, tmp_path):
    from mnema.core import uploads
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(uploads, "_free_bytes", lambda p: 1000)
    monkeypatch.setenv("UPLOAD_CONCURRENT_RESERVE", "2")
    with pytest.raises(ValueError):
        uploads._check_free_space(600)  # 600*2 > 1000
    uploads._check_free_space(400)  # 400*2 <= 1000 — проходит


# ------------------------------------------------ P2-9: notify configurable max
def test_notify_max_attempts_configurable(db, monkeypatch):
    monkeypatch.setenv("NOTIFY_MAX_ATTEMPTS", "2")
    from mnema.core.notify import NotifyService
    n = NotifyService(sender=lambda m: (_ for _ in ()).throw(
        RuntimeError("smtp")))
    rec = n.enqueue("job_failed", "s", "b", dedup_key="k1")
    n.dispatch_pending(limit=1)
    from mnema.core.db import get_session
    from mnema.core.models import Notification
    with get_session() as s:
        row = s.get(Notification, rec.id)
        assert row.attempts == 1 and row.status == "pending"
    n.dispatch_pending(limit=1)
    with get_session() as s:
        row = s.get(Notification, rec.id)
        assert row.status == "error"  # после 2 попыток


def test_notify_dispatch_async_does_not_block(db, monkeypatch):
    from mnema.core.notify import NotifyService
    sent = []
    n = NotifyService(sender=lambda m: sent.append(m))
    n.enqueue("job_failed", "s", "b", dedup_key="k2")
    n.dispatch_pending_async(limit=1)  # не должно лонить вызывающий
    import time
    for _ in range(50):
        time.sleep(0.05)
        if sent:
            break
    assert len(sent) == 1  # письмо пошло в фоне


# ------------------------------------------------ P3-15: prep-очередь в worker'е
def test_worker_queue_names_always_include_prep(monkeypatch):
    monkeypatch.setenv("WORKER_QUEUES", "asr,speaker,structure")
    import importlib
    import mnema.worker.main as wm
    names = wm._queue_names()
    assert "prep" in names


def test_worker_queue_names_default_prep_first(monkeypatch):
    monkeypatch.delenv("WORKER_QUEUES", raising=False)
    import mnema.worker.main as wm
    assert wm._queue_names() == ["prep", "asr", "speaker", "structure"]


# ------------------------------------------- P1-4 (docs): security scheme в OpenAPI
def test_openapi_advertises_api_token_security(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    spec = r.json()
    schemes = spec["components"]["securitySchemes"]
    assert schemes["ApiKeyAuth"] == {
        "type": "apiKey", "in": "header", "name": "X-API-Key",
        "description": schemes["ApiKeyAuth"]["description"]}
    assert schemes["BearerAuth"]["type"] == "http"
    assert schemes["BearerAuth"]["scheme"] == "bearer"
    assert schemes["CookieAuth"]["name"] == "mnema_session"
    assert spec["security"] == [{"ApiKeyAuth": []}, {"BearerAuth": []},
                                {"CookieAuth": []}]


def test_retention_purges_auxiliary_tables(db, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import (ConfirmEndRequest, Job, Notification,
                                   PendingCommand, SessionHealth)
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=400)
    with get_session() as s:
        j = Job(topic="recent", status="done")
        s.add(j)
        s.flush()
        s.add(Notification(kind="job_failed", subject="s", body="b",
                           to_addr="ops@example.ru", status="sent",
                           created_ts=old))
        s.add(SessionHealth(ok=True, checked_ts=old))
        s.add(PendingCommand(cmd="stop", job_id=j.id, status="pushed",
                             created_ts=old))
        s.add(ConfirmEndRequest(job_id=j.id, token="old-token",
                                status="expired", created_ts=old))
        s.commit()
    monkeypatch.setenv("RETENTION_DAYS", "180")
    from mnema.core.pipeline import retention_purge
    assert retention_purge() == 0  # job свежий
    with get_session() as s:
        assert s.query(Notification).count() == 0
        assert s.query(SessionHealth).count() == 0
        assert s.query(PendingCommand).count() == 0
        assert s.query(ConfirmEndRequest).count() == 0


def test_sweeper_counts_requeues_only_after_last_processing_entry(db, monkeypatch):
    monkeypatch.setenv("PROCESSING_STALL_MIN", "0")
    monkeypatch.setenv("PROCESSING_MAX_REQUEUES", "2")
    from mnema.core import queue as q
    monkeypatch.setattr("mnema.core.pipeline._rq_connection", lambda: object())
    monkeypatch.setattr("mnema.core.pipeline._job_task_running",
                        lambda r, jid: False)
    monkeypatch.setattr("mnema.core.pipeline._requeue_failed", lambda r, jid: 0)
    monkeypatch.setattr(q, "get_queue", lambda name: (None, "rq"))
    # фикс 12.2026: успешный enqueue = ненулевой возврат (см. предыдущий тест)
    monkeypatch.setattr(q, "enqueue_job", lambda *a, **k: "fake-rq-job")
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    jid = _mkjob("processing")
    with get_session() as s:
        for i in range(2):
            s.add(SessionEvent(job_id=jid, event="processing_requeued_full",
                               detail="old", ts=dt.datetime.now(dt.timezone.utc)))
        s.add(SessionEvent(job_id=jid, event="llm_rerun", detail="new cycle",
                           ts=dt.datetime.now(dt.timezone.utc)))
        s.commit()
    from mnema.core.pipeline import stalled_processing_watch
    out = stalled_processing_watch()
    assert out["requeued_full"] == 1
    assert out["failed"] == 0


def test_sweeper_requeues_only_entrypoint_funcs(db, monkeypatch):
    """Аудит 12.2026: _requeue_failed поднимает из FailedJobRegistry только
    точки входа (run_orchestrate/run_join). Одиночная упавшая ветка
    (run_asr_text и т.п.) без брата гналась бы с полным re-enqueue: prep
    пересоздаёт сегменты, и текст ветки лёг бы не в те строки — для веток
    sweeper делает полный re-enqueue (идемпотентный, HT-2)."""
    import rq.job as rqjob
    import rq.registry as rqreg
    from mnema.core import pipeline

    class FakeJ:
        def __init__(self, func, args):
            self.func_name = func
            self.args = args
            self.ended_at = dt.datetime.now(dt.timezone.utc)

    jobs = {
        "j1": FakeJ("mnema.worker.tasks.run_asr_text", [5]),
        "j2": FakeJ("mnema.worker.tasks.run_orchestrate", [5]),
        "j3": FakeJ("mnema.worker.tasks.run_join", [5]),
        "j4": FakeJ("mnema.worker.tasks.run_structure", [9]),
    }
    requeued: list[str] = []

    class FakeReg:
        def __init__(self, name, connection=None):
            self._name = name

        def get_job_ids(self):
            # в реальности записи лежат в реестре своей очереди
            return list(jobs) if self._name == "prep" else []

        def remove(self, jid):
            pass

        def requeue(self, jid):
            requeued.append(jid)

    monkeypatch.setattr(rqreg, "FailedJobRegistry", FakeReg)
    monkeypatch.setattr(rqjob.Job, "fetch",
                        staticmethod(lambda jid, connection=None: jobs[jid]))
    n = pipeline._requeue_failed(object(), 5)
    assert n == 2
    assert sorted(requeued) == ["j2", "j3"]


def test_retention_delete_is_atomic_against_revived_job(db):
    import datetime as _dt
    from mnema.core.db import get_session
    from mnema.core.models import Job, SessionEvent
    from mnema.core.pipeline import _delete_terminal_job

    old = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=400)
    cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=180)
    with get_session() as s:
        j = Job(topic="revived", status="done", created_ts=old)
        s.add(j)
        s.flush()
        s.add(SessionEvent(job_id=j.id, event="done_evt", detail="x"))
        jid = j.id
        s.commit()
    with get_session() as s:
        s.get(Job, jid).status = "processing"
        s.commit()
    assert _delete_terminal_job(jid, cutoff) is False
    with get_session() as s:
        assert s.get(Job, jid) is not None
        assert s.query(SessionEvent).filter_by(job_id=jid).count() == 1
    with get_session() as s:
        s.get(Job, jid).status = "done"
        s.commit()
    assert _delete_terminal_job(jid, cutoff) is True
    with get_session() as s:
        assert s.get(Job, jid) is None


# ------------------------------------------------- аудит 12.2026: /finished на cancelled
def test_finished_on_cancelled_registers_audio(client):
    """Аудит 12.2026: отмена во время записи — finished от web-bot регистрирует
    аудиофайл (UNIQUE (job_id, kind) делает повтор идемпотентным), иначе файл
    остаётся сиротой без строки audio_files."""
    from mnema.core.jobs_api import cancel_job
    from mnema.core.paths import job_dir
    jid = _mkjob("recording")
    cancel_job(jid)  # cancelled во время записи
    jd = job_dir(jid)
    body = {"webm_path": str(jd / "raw.webm"),
            "wav_path": str(jd / "meeting.wav"),
            "mp3_path": str(jd / "meeting.mp3"),
            "duration_s": 42.0, "sizes": {"wav": 10, "mp3": 5}}
    r = client.post(f"/api/jobs/{jid}/finished", json=body)
    assert r.status_code == 200
    assert r.json().get("already") is True
    r2 = client.post(f"/api/jobs/{jid}/finished", json=body)  # retry — идемпотент
    assert r2.status_code == 200
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile
    with get_session() as s:
        kinds = sorted(a.kind for a in s.scalars(
            select(AudioFile).where(AudioFile.job_id == jid)).all())
    assert kinds == ["mp3", "wav", "webm"]


def test_finished_on_done_still_noop(client):
    """done — аудио уже обработано: finished не пишет дубли AudioFile."""
    from mnema.core.pipeline import transition
    jid = _mkjob("recording")
    transition(jid, "processing")
    transition(jid, "done")
    r = client.post(f"/api/jobs/{jid}/finished",
                    json={"webm_path": "/tmp/x/raw.webm", "duration_s": 1.0})
    assert r.status_code == 200 and r.json().get("already") is True


def test_finished_recoverable_race_keeps_recovery_event(client, monkeypatch):
    """Аудит 12.2026: job был failed (recoverable), но параллельный writer
    сменил статус до transition — раньше событие recording_recovered
    терялось, хотя AudioFile-строка уже записана. Теперь событие пишется
    и в ветке гонки."""
    import mnema.api.jobs as jobs_routes
    jid = _mkjob("failed")

    def _race(*a, **kw):
        raise ValueError("Недопустимый переход статуса: cancelled -> processing")

    monkeypatch.setattr(jobs_routes, "transition", _race)
    r = client.post(f"/api/jobs/{jid}/finished", json={})
    assert r.status_code == 200
    assert r.json().get("already") is True
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    with get_session() as s:
        evs = [e.event for e in s.scalars(
            select(SessionEvent).where(SessionEvent.job_id == jid)).all()]
    assert "recording_recovered" in evs
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile
    with get_session() as s:
        assert s.scalars(select(AudioFile).where(
            AudioFile.job_id == jid)).all() == []
