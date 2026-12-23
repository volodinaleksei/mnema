"""Интеграционные тесты api + конвейера через TestClient (FF-21, 22, 34, 41).

Redis недоступен в тестах — enqueue падает в no-op (queue mode=direct);
статусы меняем через внутренние POST (как web-bot).
"""
import datetime as dt
import os
import shutil
import subprocess
import time
import wave
import struct
from pathlib import Path

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
# capability: пустые => not_configured (без live-probe)
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def test_health_shape(client, monkeypatch):
    # P2-5: не зависим от наличия реального redis по REDIS_URL
    import redis as _redis
    monkeypatch.setattr(_redis.Redis, "ping", lambda self, *a, **k: True)
    r = client.get("/health")
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "ok"
    assert j["capabilities"]["llm"]["state"] == "not_configured"
    assert j["capabilities"]["asr"]["state"] == "not_configured"
    assert "zoom_session" in j and "queue" in j


def test_request_body_limit(client, monkeypatch):
    monkeypatch.setenv("MAX_REQUEST_MB", "1")
    r = client.post("/api/jobs", content=b"x" * (2 * 1024 * 1024),
                    headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_chunked_body_without_content_length_rejected(client):
    """Аудит 12.2026 (H3): chunked-тело без Content-Length раньше проходило
    request_size_guard целиком (неограниченная буферизация в RAM)."""
    r = client.post("/api/jobs", content=(b'{"meeting_link": "1"}'
                                          for _ in range(3)),
                    headers={"content-type": "application/json"})
    assert r.status_code == 411


def test_chunked_body_allowed_on_uploads_routes(client):
    """Исключение /api/uploads/* сохранено: чанки архива имеют собственный
    потоковый cap, гард их не трогает (404 — нет такого upload, а не 411)."""
    r = client.post("/api/uploads/999999/chunk",
                    content=(b"x" for _ in range(3)))
    assert r.status_code == 404


def test_upload_chunk_only_route_exempt_from_guard(client, monkeypatch):
    """Аудит 12.2026: изъятие гарды сужено до /api/uploads/{uid}/chunk.
    Init/finalize/cancel — мелкий JSON: без гарды init парсил бы сколь
    угодно большое тело в RAM до валидации pydantic (OOM)."""
    monkeypatch.setenv("MAX_REQUEST_MB", "1")
    r = client.post("/api/uploads", content=b"x" * (2 * 1024 * 1024),
                    headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_upload_chunked_init_rejected(client):
    r = client.post("/api/uploads", content=(b"x" for _ in range(3)),
                    headers={"content-type": "application/json"})
    assert r.status_code == 411


def test_alert_body_and_subject_clipped(client, monkeypatch):
    """Аудит 12.2026: ручка внутренняя, но без потолка body (до
    MAX_REQUEST_MB) раздуло бы БД и письмо."""
    from mnema.api import jobs as jobs_mod
    monkeypatch.setattr(jobs_mod.NotifyService, "dispatch_pending_async",
                        lambda self, limit=5: None)
    big = "x" * (128 * 1024)
    r = client.post("/api/alert", json={"subject": "s" * 500, "body": big})
    assert r.status_code == 200
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import Notification
    with get_session() as s:
        n = s.scalars(select(Notification).order_by(
            Notification.id.desc())).first()
    assert n is not None
    assert len(n.body) == 64 * 1024
    assert n.subject.startswith("[Mnema]")
    assert len(n.subject) <= 210  # sanitize_subject(200) + префикс


def test_security_headers_on_pages_and_health(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    # same-origin, не no-referrer: иначе Chromium шлёт Origin: null на form POST
    # и CSRF-middleware отвечает 403 (см. tests/test_csrf_middleware.py).
    assert r.headers["referrer-policy"] == "same-origin"
    h = client.get("/health")
    assert h.headers["x-content-type-options"] == "nosniff"


def test_health_degraded_when_queue_down(client, monkeypatch):
    # P2-5: дефект (redis лежит) должен быть видим мониторингу: 503/degraded
    import redis as _redis

    def boom(self, *a, **k):
        raise _redis.exceptions.ConnectionError("down")
    monkeypatch.setattr(_redis.Redis, "ping", boom)
    r = client.get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "degraded"
    assert r.json()["queue"] is False


def test_create_job_from_invite_link(client):
    r = client.post("/api/jobs", json={
        "meeting_link": "https://us02web.zoom.us/j/9814832357?pwd=abc",
        "topic": "Planerka"})
    assert r.status_code == 200
    jid = r.json()["id"]
    assert r.json()["status"] == "scheduled"
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["zoom_meeting_id"] == "9814832357"
    # pwd НЕ в public ответе
    assert "pwd" not in g
    # но в внутреннем join-info
    ji = client.get(f"/api/jobs/{jid}/join-info").json()
    assert ji["meeting_id"] == "9814832357" and ji["pwd"] == "abc"


def test_join_info_reports_duration_limit_for_webbot(client):
    """P2-10: лимит длительности из job должен доходить до web-bot."""
    r = client.post("/api/jobs", json={
        "meeting_id": "9814832358",
        "start_at": "2030-01-01T10:00:00Z",
        "duration_max_min": 45,
    })
    assert r.status_code == 200
    jid = r.json()["id"]
    ji = client.get(f"/api/jobs/{jid}/join-info").json()
    assert ji["duration_max_min"] == 45
    assert ji["start_at"] is not None


def test_join_info_without_duration_limit(client):
    """0/не задано — лимита длительности нет (web-bot не ограничивает запись)."""
    jid = client.post("/api/jobs", json={"meeting_id": "9814832359"}).json()["id"]
    info = client.get(f"/api/jobs/{jid}/join-info").json()
    assert info["duration_max_min"] is None
    assert info["next_room_start_at"] is None


def test_join_info_reports_next_room_meeting_start(client):
    """web-bot получает start_at следующей встречи той же комнаты для удержания."""
    first = client.post("/api/jobs", json={
        "meeting_id": "9814832360",
        "start_at": "2030-01-01T10:00:00Z",
    }).json()["id"]
    client.post("/api/jobs", json={
        "meeting_id": "9999999999",
        "start_at": "2030-01-01T10:30:00Z",
    })
    client.post("/api/jobs", json={
        "meeting_id": "9814832360",
        "start_at": "2030-01-01T11:00:00Z",
    })
    info = client.get(f"/api/jobs/{first}/join-info").json()
    assert info["next_room_start_at"] is not None
    got = dt.datetime.fromisoformat(
        info["next_room_start_at"].replace("Z", "+00:00"))
    assert got == dt.datetime(2030, 1, 1, 11, 0,
                              tzinfo=dt.timezone.utc)


def test_finished_from_launching_recovers_to_processing(client):
    """Статус recording мог не дойти: /finished обязан вытащить job из launching."""
    jid = client.post("/api/jobs", json={"meeting_id": "9814832999"}).json()["id"]
    assert client.post(f"/api/jobs/{jid}/status",
                       json={"status": "launching"}).status_code == 200
    r = client.post(f"/api/jobs/{jid}/finished", json={})
    assert r.status_code == 200
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "processing"


def test_finished_relaunches_next_room_busy_job(client, monkeypatch):
    """End meeting for all: следующая встреча той же комнаты, погашенная
    room_busy на prejoin, возвращается в запуск после /finished."""
    now = dt.datetime.now(dt.timezone.utc)
    first = client.post("/api/jobs", json={
        "meeting_id": "9814832370",
        "topic": "Первая",
        "start_at": (now - dt.timedelta(minutes=30)).isoformat(),
    }).json()["id"]
    second = client.post("/api/jobs", json={
        "meeting_id": "9814832370",
        "topic": "Вторая",
        "start_at": (now - dt.timedelta(minutes=1)).isoformat(),
    }).json()["id"]
    assert client.post(f"/api/jobs/{first}/status",
                       json={"status": "launching"}).status_code == 200
    assert client.post(f"/api/jobs/{first}/status",
                       json={"status": "recording"}).status_code == 200
    assert client.post(f"/api/jobs/{second}/status", json={
        "status": "failed", "fail_reason": "room_busy",
    }).status_code == 200
    pushes = []
    monkeypatch.setattr("mnema.core.jobs_launch._queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    r = client.post(f"/api/jobs/{first}/finished",
                    json={"end_reason": "meeting_ended"})
    assert r.status_code == 200
    got = client.get(f"/api/jobs/{second}").json()
    assert got["status"] == "launching"
    assert got["fail_reason"] is None
    assert any(e["event"] == "room_busy_retry" for e in got["events"])
    assert len(pushes) == 1


def test_failed_join_relaunches_next_room_busy_job(client, monkeypatch):
    """Неудачный вход (не room_busy) освобождает комнату: соседняя встреча,
    погашенная room_busy, пока этот launch ждал входа, возвращается в запуск."""
    now = dt.datetime.now(dt.timezone.utc)
    first = client.post("/api/jobs", json={
        "meeting_id": "9814832371",
        "topic": "Первая",
        "start_at": (now - dt.timedelta(minutes=30)).isoformat(),
    }).json()["id"]
    second = client.post("/api/jobs", json={
        "meeting_id": "9814832371",
        "topic": "Вторая",
        "start_at": (now - dt.timedelta(minutes=1)).isoformat(),
    }).json()["id"]
    assert client.post(f"/api/jobs/{first}/status",
                       json={"status": "launching"}).status_code == 200
    assert client.post(f"/api/jobs/{second}/status", json={
        "status": "failed", "fail_reason": "room_busy",
    }).status_code == 200
    pushes = []
    monkeypatch.setattr("mnema.core.jobs_launch._queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    assert client.post(f"/api/jobs/{first}/status", json={
        "status": "failed", "fail_reason": "not_started",
    }).status_code == 200
    got = client.get(f"/api/jobs/{second}").json()
    assert got["status"] == "launching"
    assert got["fail_reason"] is None
    assert any(e["event"] == "room_busy_retry" for e in got["events"])
    assert len(pushes) == 1


def test_room_busy_failure_does_not_relaunch(client, monkeypatch):
    """Сбой с room_busy не перезапускает соседей: комнату занимает другая
    запись, эта задача комнату не освобождала."""
    now = dt.datetime.now(dt.timezone.utc)
    first = client.post("/api/jobs", json={
        "meeting_id": "9814832372",
        "topic": "Первая",
        "start_at": (now - dt.timedelta(minutes=30)).isoformat(),
    }).json()["id"]
    second = client.post("/api/jobs", json={
        "meeting_id": "9814832372",
        "topic": "Вторая",
        "start_at": (now - dt.timedelta(minutes=1)).isoformat(),
    }).json()["id"]
    assert client.post(f"/api/jobs/{first}/status",
                       json={"status": "launching"}).status_code == 200
    assert client.post(f"/api/jobs/{second}/status", json={
        "status": "failed", "fail_reason": "room_busy",
    }).status_code == 200
    pushes = []
    monkeypatch.setattr("mnema.core.jobs_launch._queue_push",
                        lambda key, payload: pushes.append((key, payload)) or True)
    assert client.post(f"/api/jobs/{first}/status", json={
        "status": "failed", "fail_reason": "room_busy",
    }).status_code == 200
    got = client.get(f"/api/jobs/{second}").json()
    assert got["status"] == "failed"
    assert got["fail_reason"] == "room_busy"
    assert pushes == []


def test_finished_already_processing_requeues(client, monkeypatch):
    """Повторный finished не должен навсегда оставлять job без задачи."""
    jid = client.post("/api/jobs", json={"meeting_id": "9814832998"}).json()["id"]
    assert client.post(f"/api/jobs/{jid}/status",
                       json={"status": "processing"}).status_code == 200
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **k: calls.append((a, k)) or object())
    r = client.post(f"/api/jobs/{jid}/finished", json={})
    assert r.status_code == 200
    assert calls and calls[0][0][0] == "prep"
    # P2-6: дубль не ставим, если первый run_orchestrate уже выполняется
    assert calls[0][1].get("dedupe_started") is True


@pytest.fixture()
def live_redis(monkeypatch):
    """Живой redis-server для проверки реальной RQ-постановки (skip без него)."""
    bin_path = shutil.which("redis-server")
    if bin_path is None:
        pytest.skip("redis-server недоступен")
    port = 6396
    proc = subprocess.Popen(
        [bin_path, "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        from redis import Redis
        r = Redis(port=port)
        for _ in range(100):
            try:
                r.ping()
                break
            except Exception:  # noqa: BLE001 — сервер ещё поднимается
                time.sleep(0.05)
        else:
            pytest.skip("redis-server не поднялся")
        r.flushdb()
        monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{port}/0")
        from mnema.core import queue as queue_mod
        queue_mod.reset_queue_cache()
        yield r
        queue_mod.reset_queue_cache()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_finished_retry_does_not_duplicate_started_orchestrate(live_redis, client):
    """P2-6: повторный /finished после потери ответа не ставит второй
    run_orchestrate, пока первый queued/уже выполняется; когда задача
    завершилась — новая попытка ставится."""
    from rq import Queue
    from rq.registry import StartedJobRegistry

    jid = client.post("/api/jobs", json={"meeting_id": "9814832996"}).json()["id"]
    assert client.post(f"/api/jobs/{jid}/finished", json={}).status_code == 200
    q = Queue("prep", connection=live_redis)
    assert q.count == 1
    first_id = q.get_job_ids()[0]

    # первый ещё в очереди — повторы не накапливают дублей
    for _ in range(2):
        r = client.post(f"/api/jobs/{jid}/finished", json={})
        assert r.status_code == 200 and r.json().get("already") is True
    assert q.count == 1
    assert q.get_job_ids() == [first_id]

    # worker взял задачу в работу: queued -> intermediate/started
    # (RQ 2.12 пишет started-записи через Execution; для теста достаточно
    # членства job.id в zset реестра — композитный ключ job_id:execution_id)
    reg = StartedJobRegistry("prep", connection=live_redis)
    entry = f"{first_id}:test-exec"
    live_redis.lrem(q.key, 0, first_id)
    live_redis.zadd(reg.key, {entry: time.time() + 600})
    r = client.post(f"/api/jobs/{jid}/finished", json={})
    assert r.status_code == 200
    assert q.count == 0
    assert reg.get_job_ids() == [first_id]

    # задача завершилась — started пуст, новая попытка ставится
    live_redis.zrem(reg.key, entry)
    r = client.post(f"/api/jobs/{jid}/finished", json={})
    assert r.status_code == 200
    assert q.count == 1
    assert q.get_job_ids()[0] != first_id


def test_failed_status_dispatches_notification_immediately(client, monkeypatch):
    """Письмо о сбое не ждёт 5-минутный maintenance (job 63)."""
    from mnema.core.notify import NotifyService
    calls = []
    monkeypatch.setattr(NotifyService, "dispatch_pending_async",
                        lambda self, limit=5: calls.append(limit))
    jid = client.post("/api/jobs", json={"meeting_id": "9814832997"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/status",
                    json={"status": "failed", "fail_reason": "wrong_password"})
    assert r.status_code == 200
    assert calls == [5]


def test_job_rename_returns_json_not_html(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222339"}).json()["id"]
    payload = "<img src=x onerror=alert(1)>"
    r = client.post(f"/jobs/{jid}/rename", data={"topic": payload})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["topic"] == payload


def test_finished_after_done_is_noop(client):
    jid = client.post("/api/jobs", json={"meeting_id": "9814832997"}).json()["id"]
    _to_status(client, jid, ["launching", "recording", "processing", "done"])
    r = client.post(f"/api/jobs/{jid}/finished",
                    json={"webm_path": "/etc/passwd"})
    assert r.status_code == 200
    assert r.json().get("already") is True
    detail = client.get(f"/api/jobs/{jid}").json()
    assert detail["audio"] == []


def test_create_job_from_raw_meeting_id_keeps_join_link_empty(client):
    """UI разрешает вводить номер встречи: он не должен попадать в
    join_link как есть (web-bot тогда делает page.goto('123456789'))."""
    r = client.post("/api/jobs", json={
        "meeting_link": "123456789", "topic": "Po nomeru"})
    assert r.status_code == 200
    jid = r.json()["id"]
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = s.get(Job, jid)
        assert job.zoom_meeting_id == "123456789"
        assert job.join_link is None


def test_create_job_requires_link_or_id(client):
    """Аудит 12.2026: create_job кидает ValueError на пустом входе —
    REST-роут должен отдавать 400, а не 500."""
    r = client.post("/api/jobs", json={"topic": "X"})
    assert r.status_code == 400
    assert "meeting_link" in r.json()["detail"]


def test_create_job_rejects_garbage_link(client):
    r = client.post("/api/jobs", json={"meeting_link": "not a zoom link"})
    assert r.status_code == 400


def test_job_lifecycle_events(client):
    jid = client.post("/api/jobs", json={
        "meeting_id": "123456789", "topic": "T"}).json()["id"]
    # web-bot: launching -> recording
    assert client.post(f"/api/jobs/{jid}/status", json={"status": "launching"}).status_code == 200
    assert client.post(f"/api/jobs/{jid}/status", json={"status": "recording"}).status_code == 200
    # событие
    client.post(f"/api/jobs/{jid}/events", json={"event": "joined", "detail": "ok"})
    g = client.get(f"/api/jobs/{jid}").json()
    assert any(e["event"] == "joined" for e in g["events"])


def test_invalid_status_transition_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "222333444"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/status", json={"status": "done"})
    assert r.status_code == 409  # scheduled -> done не допустимо (docs/api.md)
    assert "detail" in r.json()


def test_cancel_scheduled(client):
    jid = client.post("/api/jobs", json={"meeting_id": "555666777"}).json()["id"]
    r = client.delete(f"/api/jobs/{jid}")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"


def test_cancel_processing_job(client):
    """Кнопка «Отменить» есть и у processing: DELETE не должен давать 500."""
    jid = client.post("/api/jobs", json={"meeting_id": "555666778"}).json()["id"]
    for st in ("launching", "recording", "processing"):
        assert client.post(f"/api/jobs/{jid}/status",
                           json={"status": st}).status_code == 200
    r = client.delete(f"/api/jobs/{jid}")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "cancelled"


def test_rename_job_updates_topic(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222333",
                                         "topic": "Staroe"}).json()["id"]
    r = client.post(f"/jobs/{jid}/rename", data={"topic": "Novoe imya"})
    assert r.status_code == 200
    assert client.get(f"/api/jobs/{jid}").json()["topic"] == "Novoe imya"


def test_rename_job_empty_topic_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222334",
                                         "topic": "Staroe"}).json()["id"]
    r = client.post(f"/jobs/{jid}/rename", data={"topic": "   "})
    assert r.status_code == 422


def test_rename_job_not_found(client):
    r = client.post("/jobs/999999/rename", data={"topic": "Net"})
    assert r.status_code == 404


def test_delete_active_recording_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222335"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    r = client.post(f"/jobs/{jid}/delete", follow_redirects=False)
    assert r.status_code == 409
    assert client.get(f"/api/jobs/{jid}").status_code == 200


def test_delete_cancelled_job_removes_it(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222336",
                                         "topic": "Udalit"}).json()["id"]
    client.delete(f"/api/jobs/{jid}")  # cancelled
    r = client.post(f"/jobs/{jid}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jobs"
    assert client.get(f"/api/jobs/{jid}").status_code == 404


def test_delete_scheduled_job_removes_it(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222337",
                                         "topic": "Ne nachata"}).json()["id"]
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "scheduled"
    r = client.post(f"/jobs/{jid}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jobs"
    assert client.get(f"/api/jobs/{jid}").status_code == 404


def test_delete_launching_job_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222338"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    r = client.post(f"/jobs/{jid}/delete", follow_redirects=False)
    assert r.status_code == 409
    assert client.get(f"/api/jobs/{jid}").status_code == 200


def test_delete_job_not_found(client):
    assert client.post("/jobs/999999/delete").status_code == 404


def test_update_scheduled_job_params(client):
    jid = client.post("/api/jobs", json={
        "meeting_id": "111222401", "topic": "Staraia"}).json()["id"]
    new_start = "2030-01-01T10:00"  # datetime-local = локальное время
    r = client.post(f"/jobs/{jid}/update", follow_redirects=False, data={
        "topic": "Novaa", "meeting_link": "https://zoom.us/j/999888777"
                                        "?pwd=abcDEF123",
        "start_at": new_start, "end_at": "2030-01-01T11:30"})
    assert r.status_code == 303 and r.headers["location"] == f"/jobs/{jid}"
    j = client.get(f"/api/jobs/{jid}").json()
    assert j["topic"] == "Novaa"
    assert j["zoom_meeting_id"] == "999888777"
    assert j["start_at"].startswith("2030-01-01T07:00")  # UTC = MSK-3
    from mnema.core.secrets_store import get_pwd
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        job = s.get(Job, jid)
        ref = job.pwd_ref
        assert job.end_at.strftime("%Y-%m-%dT%H:%M") == "2030-01-01T08:30"
    assert get_pwd(ref) == "abcDEF123"


def test_update_job_empty_topic_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222402"}).json()["id"]
    r = client.post(f"/jobs/{jid}/update", data={"topic": "   "})
    assert r.status_code == 422


def test_update_job_end_before_start_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222403"}).json()["id"]
    r = client.post(f"/jobs/{jid}/update", data={
        "topic": "T", "start_at": "2030-01-01T10:30",
        "end_at": "2030-01-01T10:00"})
    assert r.status_code == 422


def test_update_job_end_only_before_stored_start_rejected(client):
    # update_job с одним end_at (без start_at): раньше такой end проходил,
    # несмотря на то что он раньше уже сохранённого начала
    import datetime as dt
    from mnema.core.jobs_api import create_job, update_job
    j = create_job(topic="T", meeting_id="111222406",
                   start_at=dt.datetime(2030, 1, 1, 10, 0,
                                        tzinfo=dt.timezone.utc))
    with pytest.raises(ValueError):
        update_job(j.id, topic="T", end_at=dt.datetime(2030, 1, 1, 9, 0,
                                                       tzinfo=dt.timezone.utc))
    update_job(j.id, topic="T", end_at=dt.datetime(2030, 1, 1, 11, 0,
                                                   tzinfo=dt.timezone.utc))


def test_update_job_bad_link_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222404"}).json()["id"]
    r = client.post(f"/jobs/{jid}/update",
                    data={"topic": "T", "meeting_link": "net-linka"})
    assert r.status_code == 422


def test_update_recording_job_rejected(client):
    jid = client.post("/api/jobs", json={"meeting_id": "111222405"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    r = client.post(f"/jobs/{jid}/update", data={"topic": "Nyelzya"})
    assert r.status_code == 422


def test_update_job_not_found(client):
    r = client.post("/jobs/999999/update", data={"topic": "Net"})
    assert r.status_code == 404


def test_leave_job_not_found(client):
    r = client.post("/api/jobs/999999/leave")
    assert r.status_code == 404


def test_leave_rejected_for_wrong_status(client):
    jid = client.post("/api/jobs", json={"meeting_id": "321321321"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/leave")  # scheduled -> не должно разрешаться
    assert r.status_code == 409


def test_leave_recording_queues_stop_and_logs_event(client, monkeypatch):
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    stops = []
    monkeypatch.setattr("mnema.core.jobs_launch.request_stop",
                        lambda job_id, reason=None: stops.append((job_id, reason)) or True)
    jid = client.post("/api/jobs", json={"meeting_id": "654654654"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    r = client.post(f"/api/jobs/{jid}/leave")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "status": "recording", "stop_queued": True}
    assert stops == [(jid, "manual_leave")]
    with get_session() as s:
        evs = s.scalars(__import__("sqlalchemy").select(SessionEvent)).all()
        assert any(e.event == "leave_requested" for e in evs)


def test_web_leave_endpoint(client, monkeypatch):
    stops = []
    monkeypatch.setattr("mnema.core.jobs_launch.request_stop",
                        lambda job_id, reason=None: stops.append(job_id) or True)
    jid = client.post("/api/jobs", json={"meeting_id": "987987987"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    r = client.post(f"/jobs/{jid}/leave")
    assert r.status_code == 200 and r.json()["stop_queued"] is True
    assert stops == [jid]


def test_health_bad_request_bad_format(client):
    # создаем job с audio без файла -> 404 на раздаче
    r = client.get("/api/jobs/999999/audio")
    assert r.status_code == 404


def _make_wav(path: Path, seconds: float = 2.0, sr: int = 16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        frames = struct.pack(f"<{int(sr*seconds)}h", *([100] * int(sr*seconds)))
        w.writeframes(frames)


def test_audio_range_request(tmp_path, monkeypatch):
    from mnema.core.db import Base, set_engine_for_test
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        # hand-in a job + wav + protocol to hit audio route via job
        jid = c.post("/api/jobs", json={"meeting_id": "700700700"}).json()["id"]
        job_dir = tmp_path / "jobs" / str(jid)
        job_dir.mkdir(parents=True, exist_ok=True)
        wavfile = job_dir / "meeting.wav"
        _make_wav(wavfile)
        from mnema.core.db import get_session
        from mnema.core.models import AudioFile, Job
        with get_session() as s:
            s.add(AudioFile(job_id=jid, kind="mp3", path=str(wavfile), bytes=wavfile.stat().st_size))
            s.commit()
        # plain
        r = c.get(f"/api/jobs/{jid}/audio?format=mp3")
        assert r.status_code == 200
        # range
        r2 = c.get(f"/api/jobs/{jid}/audio?format=mp3", headers={"range": "bytes=0-15"})
        assert r2.status_code == 206
        assert r2.headers["content-range"].startswith("bytes 0-15/")
        assert len(r2.content) == 16


def test_ics_import_creates_jobs(client):
    ics = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:1@x
DTSTART:20261001T100000Z
DTEND:20261001T110000Z
SUMMARY:Sprint review
DESCRIPTION:Join: https://us05web.zoom.us/j/999888777?pwd=zz9
END:VEVENT
END:VCALENDAR"""
    r = client.post("/jobs/import-ics", files={"file": ("x.ics", ics, "text/calendar")})
    assert r.status_code == 200 and r.json()["imported"] == 1
    jobs = client.get("/api/jobs").json()
    assert any(j["zoom_meeting_id"] == "999888777" for j in jobs)


def test_voice_profile_gate_consent(client):
    # без согласия -> 400
    r = client.post("/api/voice-profiles", json={"employee_name": "X", "consent": False})
    assert r.status_code == 400
    r2 = client.post("/api/voice-profiles", json={"employee_name": "X", "consent": True})
    assert r2.status_code == 200
    vid = r2.json()["id"]
    lst = client.get("/api/voice-profiles").json()
    assert any(v["id"] == vid for v in lst)


def test_web_pages_render(client):
    for path in ["/", "/jobs", "/protocols", "/reviews", "/voices"]:
        r = client.get(path)
        assert r.status_code == 200, path


def test_jobs_page_renamed_and_start_now_option(client):
    r = client.get("/jobs")
    assert "Запланировать встречу" in r.text
    assert "Запланировать задачу" not in r.text
    assert 'name="start_now"' in r.text
    assert 'name="end_at"' in r.text
    assert 'step="60"' in r.text


def test_web_job_create_start_now_ignores_start_at(client):
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).isoformat()
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/123123123",
        "topic": "Idushchaya", "start_now": "1", "start_at": future},
        follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/jobs/")
    jobs = client.get("/api/jobs").json()
    j = next(x for x in jobs if x["zoom_meeting_id"] == "123123123")
    started = dt.datetime.fromisoformat(j["start_at"])
    if started.tzinfo is None:
        started = started.replace(tzinfo=dt.timezone.utc)
    assert abs((started - dt.datetime.now(dt.timezone.utc)).total_seconds()) < 300


def test_web_job_create_schedule_keeps_start_at(client):
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).replace(microsecond=0)
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/456456456",
        "topic": "Pozzhe", "start_at": future.isoformat()},
        follow_redirects=False)
    assert r.status_code == 303
    jobs = client.get("/api/jobs").json()
    j = next(x for x in jobs if x["zoom_meeting_id"] == "456456456")
    started = dt.datetime.fromisoformat(j["start_at"]).replace(tzinfo=dt.timezone.utc)
    assert started == future


def test_web_job_create_invalid_link_redirects_with_error(client):
    r = client.post("/jobs/create", data={
        "meeting_link": "https://example.com/not-zoom",
        "topic": "Bad", "start_now": "1"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs?error=link"
    jobs = client.get("/api/jobs").json()
    assert all(x.get("topic") != "Bad" for x in jobs)


def test_web_job_create_start_at_is_moscow_time(client):
    """datetime-local без offset = время оператора (МСК), не UTC."""
    naive = "2026-10-01T16:00"
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/777777771",
        "topic": "MskTime", "start_at": naive}, follow_redirects=False)
    assert r.status_code == 303
    j = next(x for x in client.get("/api/jobs").json()
             if x["zoom_meeting_id"] == "777777771")
    started = dt.datetime.fromisoformat(j["start_at"]).replace(tzinfo=dt.timezone.utc)
    assert started == dt.datetime(2026, 10, 1, 13, 0, tzinfo=dt.timezone.utc)


def test_web_job_create_end_at_is_moscow_time(client):
    naive = "2026-10-01T17:30"
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/777777772",
        "topic": "EndMsk", "start_at": "2026-10-01T16:00", "end_at": naive},
        follow_redirects=False)
    assert r.status_code == 303
    j = next(x for x in client.get("/api/jobs").json()
             if x["zoom_meeting_id"] == "777777772")
    ji = client.get(f"/api/jobs/{j['id']}/join-info")
    assert ji.status_code == 200
    end_at = ji.json()["end_at"]
    assert end_at is not None
    end = dt.datetime.fromisoformat(end_at)
    if end.tzinfo is None:
        end = end.replace(tzinfo=dt.timezone.utc)
    assert end == dt.datetime(2026, 10, 1, 14, 30, tzinfo=dt.timezone.utc)


def test_web_job_create_end_before_start_rejected(client):
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/777777773",
        "topic": "BadEnd", "start_at": "2026-10-01T17:00", "end_at": "2026-10-01T16:00"},
        follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs?error=end_before_start"
    jobs = client.get("/api/jobs").json()
    assert all(x.get("topic") != "BadEnd" for x in jobs)


def test_web_job_create_end_at_without_start_allowed(client):
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/777777774",
        "topic": "EndOnly", "end_at": "2026-10-01T16:00"},
        follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/jobs/")


def test_active_jobs_endpoint_is_not_limited_to_200(client):
    """Deploy-guard не должен терять активную запись за 200 архивных job'ов."""
    import datetime as _dt
    from mnema.core.db import get_session
    from mnema.core.models import Job

    when = _dt.datetime(2026, 1, 1, 10, 0, tzinfo=_dt.timezone.utc)
    with get_session() as s:
        for i in range(205):
            s.add(Job(topic=f"archive-{i}", status="done", start_at=when))
        s.add(Job(topic="live-recording", status="recording", start_at=when))
        s.commit()

    active = client.get("/api/jobs/active").json()
    assert [j["topic"] for j in active] == ["live-recording"]


def test_api_job_split_fields_and_detail_block(client):
    """payload /api/jobs/{jid}: parent_job_id, child_job_ids, split; страница
    встречи показывает родителя и детей после разделения."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    r = client.post("/api/jobs", json={"meeting_id": "555000111", "topic": "Двойник"})
    jid = r.json()["id"]
    with get_session() as s:
        parent = s.get(Job, jid)
        parent.split_json = {"boundaries": [{"t": 2760.0, "confidence": 0.9,
                                             "topic_before": "Двойник",
                                             "topic_after": "Хвост"}],
                             "model": "m", "skipped": None, "ts": "2026-10-08"}
        child = Job(source="split", parent_job_id=jid, topic="Хвост",
                    status="processing", created_by="split",
                    split_json={"parent": jid, "boundary_t": 2760.0,
                                "ts": "2026-10-08"})
        s.add(child)
        s.commit()
        cid = child.id
    g = client.get(f"/api/jobs/{jid}").json()
    assert g["parent_job_id"] is None
    assert g["child_job_ids"] == [cid]
    assert g["split"]["boundaries"][0]["t"] == 2760.0
    gc = client.get(f"/api/jobs/{cid}").json()
    assert gc["parent_job_id"] == jid
    page = client.get(f"/jobs/{jid}")
    assert page.status_code == 200
    assert "Запись разделена" in page.text and f"/jobs/{cid}" in page.text
    page_c = client.get(f"/jobs/{cid}")
    assert "Запись разделена" in page_c.text
    assert f"Часть разделённой встречи #{jid}" in page_c.text


def test_web_job_detail_shows_planned_end(client):
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/777777775",
        "topic": "ShowEnd", "start_at": "2026-10-01T16:00", "end_at": "2026-10-01T17:30"},
        follow_redirects=False)
    assert r.status_code == 303
    page = client.get(r.headers["location"])
    assert page.status_code == 200
    assert "Плановое окончание (МСК)" in page.text
    assert "17:30" in page.text


def test_web_job_detail_hides_planned_end_when_absent(client):
    r = client.post("/jobs/create", data={
        "meeting_link": "https://us05web.zoom.us/j/777777776",
        "topic": "NoEnd", "start_at": "2026-10-01T16:00"},
        follow_redirects=False)
    assert r.status_code == 303
    page = client.get(r.headers["location"])
    assert page.status_code == 200
    assert "Плановое окончание (МСК)" not in page.text


def test_web_job_create_invalid_link_empty(client):
    r = client.post("/jobs/create", data={"meeting_link": "", "start_now": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/jobs?error=link"


def test_web_jobs_shows_link_error_banner(client):
    r = client.get("/jobs?error=link")
    assert r.status_code == 200
    assert "Некорректная ссылка Zoom" in r.text


def test_web_job_create_plain_meeting_id_accepted(client):
    r = client.post("/jobs/create", data={
        "meeting_link": "123456789", "start_now": "1", "topic": "OnlyId"},
        follow_redirects=False)
    assert r.status_code == 303
    jobs = client.get("/api/jobs").json()
    assert any(x["zoom_meeting_id"] == "123456789" for x in jobs)


def test_reviews_page_with_pending(client):
    """Регресс: .limit() на scalars ломали страницы /reviews при непустых очередях."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    jid = client.post("/api/jobs", json={"meeting_id": "810810810"}).json()["id"]
    with get_session() as s:
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_UNKNOWN", similarity=0.51))
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_UNKNOWN", diar_label="SPEAKER_UNKNOWN",
                      t_start=0.0, t_end=2.0, text="test", speaker_source="unresolved",
                      needs_review=True))
        s.commit()
    r = client.get("/reviews")
    assert r.status_code == 200
    assert "SPEAKER_UNKNOWN" in r.text
    api = client.get("/api/reviews?status=pending").json()
    assert api and api[0]["cluster_label"] == "SPEAKER_UNKNOWN"


def test_reviews_page_shows_voiceprint_candidate(client):
    """Страница уточнений показывает вероятного кандидата и сходство.

    `r.candidate` — не поле модели, поэтому route передаёт карту кандидатов;
    без неё все кластеры выглядели как «голос не опознан»."""
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, VoiceProfile
    jid = client.post("/api/jobs", json={"meeting_id": "810810811"}).json()["id"]
    with get_session() as s:
        v = VoiceProfile(employee_name="Волков Игорь Алексеевич",
                         embedding=[1.0, 0.0])
        s.add(v)
        s.flush()
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_08",
                            candidate_profile_id=v.id, similarity=0.512))
        s.commit()
    html = client.get("/reviews").text
    assert "Возможно, это" in html
    assert "Волков Игорь Алексеевич" in html
    assert "51%" in html


def test_reviews_candidate_card_still_offers_registry_dropdown(client):
    """Регресс: при найденном кандидате из карточки пропадал выбор
    существующего сотрудника — оставались только «Да, это он» и создание
    нового профиля. Реестр должен быть доступен всегда."""
    import re
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, VoiceProfile
    jid = client.post("/api/jobs", json={"meeting_id": "810810813"}).json()["id"]
    with get_session() as s:
        cand = VoiceProfile(employee_name="Бородин Александр Владимирович",
                            embedding=[1.0, 0.0])
        other = VoiceProfile(employee_name="Петров Пётр Петрович")
        s.add_all([cand, other])
        s.flush()
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_00",
                            candidate_profile_id=cand.id, similarity=0.50))
        s.commit()
    html = client.get("/reviews").text
    assert "Да, это Бородин Александр Владимирович" in html
    option_names = re.findall(r'<option value="\d+">([^<]+)</option>', html)
    assert "Петров Пётр Петрович" in option_names


def test_reviews_page_shows_best_similarity_without_candidate(client):
    """Ниже порога hint кандидата нет, но лучшее сходство показываем."""
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    jid = client.post("/api/jobs", json={"meeting_id": "810810812"}).json()["id"]
    with get_session() as s:
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_05",
                            similarity=0.38))
        s.commit()
    html = client.get("/reviews").text
    assert "лучшее сходство 38%" in html


def test_reviews_page_filtered_by_job(client):
    """Ссылка из встречи ведёт на уточнения только этой встречи."""
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    jid1 = client.post("/api/jobs", json={"meeting_id": "111000111"}).json()["id"]
    jid2 = client.post("/api/jobs", json={"meeting_id": "222000222"}).json()["id"]
    with get_session() as s:
        s.add(ReviewRequest(job_id=jid1, cluster_label="CLUSTER_ONE"))
        s.add(ReviewRequest(job_id=jid2, cluster_label="CLUSTER_TWO"))
        s.commit()
    r = client.get(f"/reviews?job_id={jid1}")
    assert r.status_code == 200
    assert "CLUSTER_ONE" in r.text
    assert "CLUSTER_TWO" not in r.text
    allr = client.get("/reviews")
    assert "CLUSTER_ONE" in allr.text and "CLUSTER_TWO" in allr.text


def test_protocols_reviews_pages_show_topic_of_linked_job(client):
    """Страницы грузят только связанные встречи — темы при этом на месте,
    чужие встречи в /protocols не пасут."""
    from mnema.core.db import get_session
    from mnema.core.models import Protocol, ReviewRequest
    jid = client.post("/api/jobs", json={"meeting_id": "111222333",
                                         "topic": "Тема протокола"}).json()["id"]
    client.post("/api/jobs", json={"meeting_id": "444555666",
                                   "topic": "Фоновая"}).json()["id"]
    with get_session() as s:
        s.add(Protocol(job_id=jid, json_data={}))
        s.add(ReviewRequest(job_id=jid, cluster_label="SPK_9"))
        s.commit()
    html = client.get("/protocols").text
    assert "Тема протокола" in html
    assert "Фоновая" not in html
    html2 = client.get("/reviews").text
    assert "SPK_9" in html2 and "Тема протокола" in html2


def _make_review_fixture(client):
    """Job в awaiting_review + pending review + сегменты + meeting.wav (3 s)."""
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    jid = client.post("/api/jobs", json={"meeting_id": "900900900"}).json()["id"]
    for st in ("launching", "recording", "processing", "awaiting_review"):
        assert client.post(f"/api/jobs/{jid}/status", json={"status": st}).status_code == 200
    import os
    wav_dir = Path(os.environ["DATA_DIR"]) / "jobs" / str(jid)
    wav_dir.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_dir / "meeting.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(struct.pack("<51200h", *([100] * 51200)))
    with get_session() as s:
        rid_row = ReviewRequest(job_id=jid, cluster_label="SPEAKER_00", similarity=0.2)
        s.add(rid_row)
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_00", diar_label="SPEAKER_00",
                      t_start=0.0, t_end=3.0, text="привет", speaker_source="unresolved",
                      needs_review=True))
        s.commit()
        return jid, rid_row.id


def test_reviews_profile_dropdown_sorted(client):
    """Сотрудники в выпадающем списке очереди уточнений идут по ФИО."""
    import re
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, VoiceProfile
    jid = client.post("/api/jobs", json={"meeting_id": "700700700"}).json()["id"]
    with get_session() as s:
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_X"))
        for name in ["Яковлев П. П.", "иванов И. И.", "Сидоров А. Б."]:
            s.add(VoiceProfile(employee_name=name))
        s.commit()
    html = client.get("/reviews").text
    names = re.findall(r'<option value="\d+">([^<]+)</option>', html)
    assert names == ["иванов И. И.", "Сидоров А. Б.", "Яковлев П. П."]
    assert html.index('— создать нового') < html.index('иванов')


def test_review_create_new_makes_voice_profile(client):
    """Регресс: 'Создать нового' в /reviews без флага create_new не создавал профиль."""
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    jid, rid = _make_review_fixture(client)
    r = client.post(f"/api/reviews/{rid}",
                    json={"employee_name": "Иванов И. И.", "create_new": True})
    assert r.status_code == 200
    lst = client.get("/api/voice-profiles").json()
    assert any(p["employee_name"] == "Иванов И. И." for p in lst)
    with get_session() as s:
        rev = s.get(ReviewRequest, rid)
        assert rev.status == "confirmed" and rev.candidate_profile_id is not None
        seg = s.scalars(select(Segment).where(Segment.job_id == jid)).first()
        assert seg.speaker_name == "Иванов И. И."
        assert seg.needs_review is False


def _pyannote_embedding_cached() -> bool:
    """Тест требует живой gated-модули pyannote/embedding (аудит 12.2026):
    без HF_TOKEN/сети на чистой машине он падал или уходил в сеть на 19 c.
    Skip при отсутствии модели в локальном HF-кэше (network-off политика
    тестов этого репо)."""
    try:
        from huggingface_hub import try_to_load_from_cache
    except Exception:  # noqa: BLE001 — нет huggingface_hub: бэкенда нет
        return False
    for fn in ("pytorch_model.bin", "model.safetensors"):
        if try_to_load_from_cache("pyannote/embedding", filename=fn) is not None:
            return True
    return False


@pytest.mark.skipif(not _pyannote_embedding_cached(),
                    reason="pyannote/embedding не в локальном HF-кэше")
def test_review_create_new_embeds_cluster(client):
    """Новый профиль получает embedding кластера, иначе он никогда не сматчится."""
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    jid, rid = _make_review_fixture(client)
    r = client.post(f"/api/reviews/{rid}",
                    json={"employee_name": "Петрова А. П.", "create_new": True})
    assert r.status_code == 200
    with get_session() as s:
        v = s.scalars(select(VoiceProfile).where(
            VoiceProfile.employee_name == "Петрова А. П.")).first()
        assert v is not None
        assert v.embedding, "embedding кластера не вычислен"


def test_review_create_new_empty_name_rejected(client):
    """P3-9: ответ 'создать нового' с пустым ФИО — 400, без профиля и без 500."""
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment, VoiceProfile
    jid, rid = _make_review_fixture(client)
    for bad in ("", "   ", "\t\n"):
        r = client.post(f"/api/reviews/{rid}",
                        json={"employee_name": bad, "create_new": True})
        assert r.status_code == 400
    assert client.get("/api/voice-profiles").json() == []
    with get_session() as s:
        rev = s.get(ReviewRequest, rid)
        assert rev.status == "pending" and rev.candidate_profile_id is None
        seg = s.scalars(select(Segment).where(Segment.job_id == jid)).first()
        assert seg.speaker_name is None and seg.needs_review is True
        assert s.scalars(select(VoiceProfile)).first() is None


def test_review_name_only_empty_name_rejected(client):
    """P3-9: имя без профиля (create_new=False) тоже не может быть пустым."""
    from sqlalchemy import select
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment, VoiceProfile
    jid, rid = _make_review_fixture(client)
    r = client.post(f"/api/reviews/{rid}", json={"employee_name": "   "})
    assert r.status_code == 400
    with get_session() as s:
        assert s.get(ReviewRequest, rid).status == "pending"
        seg = s.scalars(select(Segment).where(Segment.job_id == jid)).first()
        assert seg.speaker_name is None and seg.needs_review is True
        assert s.scalars(select(VoiceProfile)).first() is None


def test_review_name_only_without_create_new_makes_no_profile(client):
    """Старое поведение: без create_new именует сегменты, но профиль в реестр не попадает."""
    from mnema.core.db import get_session
    from mnema.core.models import VoiceProfile
    from sqlalchemy import select
    before = len(client.get("/api/voice-profiles").json())
    jid, rid = _make_review_fixture(client)
    r = client.post(f"/api/reviews/{rid}", json={"employee_name": "Сидоров В. В."})
    assert r.status_code == 200
    assert len(client.get("/api/voice-profiles").json()) == before
    with get_session() as s:
        assert s.scalars(select(VoiceProfile).where(
            VoiceProfile.employee_name == "Сидоров В. В.")).first() is None


def test_review_create_new_reuses_profile_with_same_name(client):
    """Повторное 'Создать нового' с тем же ФИО не создаёт дубль в реестре."""
    jid1, rid1 = _make_review_fixture(client)
    client.post(f"/api/reviews/{rid1}",
                json={"employee_name": "Дубль Д. Д.", "create_new": True})
    cnt1 = sum(1 for p in client.get("/api/voice-profiles").json()
               if p["employee_name"] == "Дубль Д. Д.")
    jid2, rid2 = _make_review_fixture(client)
    client.post(f"/api/reviews/{rid2}",
                json={"employee_name": "Дубль Д. Д.", "create_new": True})
    cnt2 = sum(1 for p in client.get("/api/voice-profiles").json()
               if p["employee_name"] == "Дубль Д. Д.")
    assert cnt1 == 1 and cnt2 == 1


def _make_two_segment_cluster(client):
    """Job в awaiting_review + pending review + два сегмента кластера."""
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    jid = client.post("/api/jobs", json={"meeting_id": "710710710"}).json()["id"]
    for st in ("launching", "recording", "processing", "awaiting_review"):
        client.post(f"/api/jobs/{jid}/status", json={"status": st})
    with get_session() as s:
        r = ReviewRequest(job_id=jid, cluster_label="SPEAKER_00", similarity=0.2)
        s.add(r)
        s.commit()
        rid = r.id
        seg1 = Segment(job_id=jid, speaker_id="SPEAKER_00", diar_label="SPEAKER_00",
                       t_start=0.0, t_end=3.0, text="остался", speaker_source="unresolved",
                       needs_review=True)
        seg2 = Segment(job_id=jid, speaker_id="SPEAKER_00", diar_label="SPEAKER_00",
                       t_start=5.0, t_end=8.0, text="чужой", speaker_source="unresolved",
                       needs_review=True)
        s.add_all([seg1, seg2])
        s.commit()
        return jid, rid, seg1.id, seg2.id


def test_exclude_segment_moves_it_to_new_cluster(client):
    """Удаление фрагмента из кластера: сегмент уходит в отдельный кластер + своя pending заявка."""
    from mnema.core.db import get_session
    from sqlalchemy import select
    from mnema.core.models import Segment, ReviewRequest
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    r = client.delete(f"/api/reviews/{rid}/segments/{s2}")
    assert r.status_code == 200
    new_label = r.json()["cluster_label"]
    assert new_label.startswith("SPEAKER_00-x")
    with get_session() as s:
        seg = s.get(Segment, s2)
        assert seg.speaker_id == new_label
        assert seg.needs_review is True and seg.speaker_name is None
        remaining = s.scalars(select(Segment).where(
            Segment.job_id == jid, Segment.speaker_id == "SPEAKER_00")).all()
        assert [x.id for x in remaining] and s2 not in [x.id for x in remaining]
        nr = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == jid,
            ReviewRequest.cluster_label == new_label,
            ReviewRequest.status == "pending")).first()
        assert nr is not None


def test_exclude_segment_answer_applies_only_to_remaining(client):
    """После удаления сегмента ответ по review переименоывает только остальные."""
    from mnema.core.db import get_session
    from sqlalchemy import select
    from mnema.core.models import Segment
    jid, rid, s1, s2 = _make_two_segment_cluster(client)
    assert client.delete(f"/api/reviews/{rid}/segments/{s2}").status_code == 200
    r = client.post(f"/api/reviews/{rid}", json={"employee_name": "Иванов И. И."})
    assert r.status_code == 200
    with get_session() as s:
        seg1 = s.get(Segment, s1)
        seg2 = s.get(Segment, s2)
        assert seg1.speaker_name == "Иванов И. И." and seg1.needs_review is False
        assert seg2.speaker_name is None and seg2.needs_review is True


def test_exclude_segment_not_found_wrong_job_or_cluster(client):
    jid, rid, s1, _s2 = _make_two_segment_cluster(client)
    assert client.delete(f"/api/reviews/{rid}/segments/999999").status_code == 404
    other = jid + 1000
    assert client.delete(f"/api/reviews/{other}/segments/{s1}").status_code == 404


def test_exclude_segment_confirmed_review_rejected(client):
    """Нельзя вырвать фрагмент из уже отвеченного review-request."""
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    client.post(f"/api/reviews/{rid}", json={"employee_name": "Orlov O. O."})
    assert client.delete(f"/api/reviews/{rid}/segments/{s2}").status_code == 409


def test_exclude_segment_twice_creates_one_duplicate_request(client):
    """Повторное удаление фрагмента из уже выделенного кластера не создаёт
    второй дубль заявок."""
    from mnema.core.db import get_session
    from sqlalchemy import func, select
    from mnema.core.models import ReviewRequest
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    first = client.delete(f"/api/reviews/{rid}/segments/{s2}").json()["cluster_label"]
    new = client.get("/api/reviews?status=pending").json()
    rid2 = next(x["id"] for x in new if x["cluster_label"] == first)
    r = client.delete(f"/api/reviews/{rid2}/segments/{s2}")
    assert r.status_code == 200
    new_label = r.json()["cluster_label"]
    assert r.json()["review_closed"] is True
    with get_session() as s:
        cnt = s.scalar(select(func.count()).select_from(ReviewRequest).where(
            ReviewRequest.job_id == jid,
            ReviewRequest.cluster_label == first,
            ReviewRequest.status == "pending"))
        assert cnt == 0
        pending_new = s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == jid,
            ReviewRequest.cluster_label == new_label,
            ReviewRequest.status == "pending")).all()
        assert len(pending_new) == 1


def test_reviews_page_shows_all_cluster_segments(client):
    """Регресс: в /reviews кластер резался по limit(5) без порядка — после
    удаления фрагмента вниз выскакивали ранее скрытые фрагменты."""
    from mnema.core.db import get_session
    from sqlalchemy import select
    from mnema.core.models import ReviewRequest, Segment
    jid = client.post("/api/jobs", json={"meeting_id": "620620620"}).json()["id"]
    with get_session() as s:
        s.add(ReviewRequest(job_id=jid, cluster_label="SPEAKER_00", similarity=0.2))
        for i in range(7):
            s.add(Segment(job_id=jid, speaker_id="SPEAKER_00", diar_label="SPEAKER_00",
                          t_start=float(i * 10), t_end=float(i * 10 + 5),
                          text=f"frag{i}", speaker_source="unresolved",
                          needs_review=True))
        s.commit()
        ids = {seg.text: seg.id for seg in s.scalars(select(Segment).where(
            Segment.job_id == jid)).all()}
    page = client.get("/reviews").text
    for text in ids:
        assert text in page
    rid = client.get("/api/reviews?status=pending").json()[0]["id"]
    assert client.delete(f"/api/reviews/{rid}/segments/{ids['frag2']}").status_code == 200
    page2 = client.get("/reviews").text
    for text in [t for t in ids if t != "frag2"]:
        assert text in page2
    assert page2.count("frag2") == 1


def test_delete_last_segment_closes_empty_review(client, monkeypatch):
    """Регресс: удаление единственного фрагмента закрывает пустую заявку
    (иначе заявка без эталонных фрагментов навечно висит в очереди)."""
    from mnema.core.db import get_session
    from sqlalchemy import select
    from mnema.core.models import Job, ReviewRequest
    monkeypatch.setattr("mnema.core.queue.enqueue_job", lambda *a, **k: None)
    jid, rid, sid = _make_single_segment_cluster(client)
    r = client.delete(f"/api/reviews/{rid}/segments/{sid}")
    assert r.status_code == 200
    assert r.json()["review_closed"] is True
    with get_session() as s:
        assert s.get(ReviewRequest, rid).status == "superseded"
        # фрагменты в новом подкластере — job ждёт уточнения по нему
        assert s.get(Job, jid).status == "awaiting_review"
        assert len(s.scalars(select(ReviewRequest).where(
            ReviewRequest.job_id == jid,
            ReviewRequest.status == "pending")).all()) == 1


def _make_single_segment_cluster(client):
    """Job в awaiting_review + pending review + один сегмент (после exclusions)."""
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest, Segment
    jid = client.post("/api/jobs", json={"meeting_id": "720720720"}).json()["id"]
    for st in ("launching", "recording", "processing", "awaiting_review"):
        client.post(f"/api/jobs/{jid}/status", json={"status": st})
    with get_session() as s:
        r = ReviewRequest(job_id=jid, cluster_label="SPEAKER_01", similarity=0.1)
        s.add(r)
        s.commit()
        seg = Segment(job_id=jid, speaker_id="SPEAKER_01", diar_label="SPEAKER_01",
                      t_start=0.0, t_end=3.0, text="dva golosa",
                      speaker_source="unresolved", needs_review=True)
        s.add(seg)
        s.commit()
        return jid, r.id, seg.id


def test_exclude_from_analysis_marks_segment(client):
    """POST .../exclude: сегмент excluded, needs_review снят, кластер жив."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    r = client.post(f"/api/reviews/{rid}/segments/{s2}/exclude")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "cluster_closed": False, "job_done": False}
    with get_session() as s:
        seg = s.get(Segment, s2)
        assert seg.excluded is True
        assert seg.needs_review is False
        assert seg.speaker_source == "excluded"


def test_exclude_from_analysis_closes_last_review_and_resumes(client, monkeypatch):
    """Последний фрагмент кластера исключён — закрывает review и возобновляет LLM."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **k: calls.append(a))
    jid, rid, sid = _make_single_segment_cluster(client)
    r = client.post(f"/api/reviews/{rid}/segments/{sid}/exclude")
    assert r.status_code == 200
    assert r.json()["cluster_closed"] is True and r.json()["job_done"] is True
    with get_session() as s:
        assert s.get(Segment, sid).excluded is True
        rev = s.get(ReviewRequest, rid)
        assert rev.status == "excluded"
        assert s.get(Job, jid).status == "processing"
    assert ("structure", "mnema.worker.tasks.run_structure", jid) in calls


def test_exclude_from_analysis_not_found_and_confirmed(client):
    jid, rid, s1, _s2 = _make_two_segment_cluster(client)
    assert client.post(f"/api/reviews/{rid}/segments/999999/exclude").status_code == 404
    client.post(f"/api/reviews/{rid}", json={"employee_name": "Petrov P. P."})
    assert client.post(f"/api/reviews/{rid}/segments/{s1}/exclude").status_code == 409


def test_excluded_segments_skip_steno_and_protocol(client):
    """Исключённый сегмент не попадает в steno.md и протокольный транскрипт."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    from sqlalchemy import select
    from mnema.worker import tasks
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    with get_session() as s:
        s.get(Segment, s2).text = "чужой"
        s.commit()
    client.post(f"/api/reviews/{rid}/segments/{s2}/exclude")
    p = tasks._job_paths(jid)
    tasks._write_steno(jid, p)
    steno = p["steno"].read_text(encoding="utf-8")
    assert "остался" in steno and "чужой" not in steno
    with get_session() as s:
        segs = s.scalars(select(Segment).where(
            Segment.job_id == jid, Segment.excluded.is_(False)
        ).order_by(Segment.t_start)).all()
    lines = tasks._transcript_lines(segs)
    assert "чужой" not in lines and "остался" in lines


# ---- mix-voices: 'микс двух голосов' вместо распознавания ----------------

def test_mix_segment_marks_voice_mix_keeps_cluster_pending(client):
    """POST .../mix: speaker_source=voice_mix, needs_review снят, сегмент не
    excluded; в кластере ещё есть уточняемый фрагмент — review жив."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    r = client.post(f"/api/reviews/{rid}/segments/{s2}/mix")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "cluster_closed": False, "job_done": False}
    with get_session() as s:
        seg = s.get(Segment, s2)
        assert seg.speaker_source == "voice_mix"
        assert seg.needs_review is False
        assert seg.excluded is False


def test_mix_segment_clears_hint_name(client):
    """Mix фрагмента с hint-именем: имя снято — под ним два человека."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    with get_session() as s:
        seg = s.get(Segment, s2)
        seg.speaker_name = "Sidorov S. S."  # как после verdict'а hint
        s.commit()
    assert client.post(f"/api/reviews/{rid}/segments/{s2}/mix").status_code == 200
    with get_session() as s:
        seg = s.get(Segment, s2)
        assert seg.speaker_source == "voice_mix"
        assert seg.speaker_name is None


def test_mix_last_pending_segment_closes_review_as_mixed_and_resumes(client,
                                                                     monkeypatch):
    """Последний уточняемый фрагмент помечен миксом — review закрывается
    (status=mixed), анализ возобновляется."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **k: calls.append(a))
    jid, rid, sid = _make_single_segment_cluster(client)
    r = client.post(f"/api/reviews/{rid}/segments/{sid}/mix")
    assert r.status_code == 200
    assert r.json()["cluster_closed"] is True and r.json()["job_done"] is True
    with get_session() as s:
        seg = s.get(Segment, sid)
        assert seg.speaker_source == "voice_mix" and seg.needs_review is False
        assert s.get(ReviewRequest, rid).status == "mixed"
        assert s.get(Job, jid).status == "processing"
    assert ("structure", "mnema.worker.tasks.run_structure", jid) in calls


def test_mix_segment_not_found_and_confirmed(client):
    jid, rid, s1, _s2 = _make_two_segment_cluster(client)
    assert client.post(f"/api/reviews/{rid}/segments/999999/mix").status_code == 404
    client.post(f"/api/reviews/{rid}", json={"employee_name": "Sidorov S. S."})
    assert client.post(f"/api/reviews/{rid}/segments/{s1}/mix").status_code == 409


def test_mix_excluded_segment_rejected(client):
    jid, rid, s1, _s2 = _make_two_segment_cluster(client)
    client.post(f"/api/reviews/{rid}/segments/{s1}/exclude")
    assert client.post(f"/api/reviews/{rid}/segments/{s1}/mix").status_code == 409


def test_mixed_segment_stays_in_steno_with_two_voices_tag(client):
    """Микс-не-голос остаётся в стенограмме и входе LLM с пометкой двух
    голосов (в отличие от excluded)."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    from sqlalchemy import select
    from mnema.worker import tasks
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    client.post(f"/api/reviews/{rid}/segments/{s2}/mix")
    p = tasks._job_paths(jid)
    tasks._write_steno(jid, p)
    steno = p["steno"].read_text(encoding="utf-8")
    assert "чужой" in steno and "[два голоса]" in steno
    with get_session() as s:
        segs = s.scalars(select(Segment).where(
            Segment.job_id == jid, Segment.excluded.is_(False)
        ).order_by(Segment.t_start)).all()
    lines = tasks._transcript_lines(segs)
    assert "[два голоса]" in lines and "чужой" in lines


def test_mixed_segment_disappears_from_reviews_cluster_page(client):
    """Регресс: после «Микс голосов» фрагмент оставался в карточке кластера
    на /reviews — фильтр резал список только по excluded. Микс — не эталон
    голоса: из карточки он должен исчезнуть, остальные фрагменты остаться."""
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    assert client.get(f"/reviews?job_id={jid}").text.count("чужой") == 1
    assert client.post(f"/api/reviews/{rid}/segments/{s2}/mix").status_code == 200
    page = client.get(f"/reviews?job_id={jid}").text
    assert "чужой" not in page
    assert "остался" in page


# ---- skip-speaker: 'пропустить' — реплика без указания говорящего ---------

def test_skip_segment_marks_voice_skip_keeps_cluster_pending(client):
    """POST .../skip: speaker_source=voice_skip, needs_review и hint-имя сняты,
    сегмент не excluded; в кластере ещё есть уточняемый фрагмент — review жив."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    with get_session() as s:
        seg = s.get(Segment, s2)
        seg.speaker_name = "Sidorov S. S."
        s.commit()
    r = client.post(f"/api/reviews/{rid}/segments/{s2}/skip")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "cluster_closed": False, "job_done": False}
    with get_session() as s:
        seg = s.get(Segment, s2)
        assert seg.speaker_source == "voice_skip"
        assert seg.needs_review is False
        assert seg.speaker_name is None
        assert seg.excluded is False


def test_skip_last_pending_segment_closes_review_as_skipped_and_resumes(client,
                                                                        monkeypatch):
    """Последний уточняемый фрагмент пропущен — review закрывается
    (status=skipped), анализ возобновляется."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest, Segment
    calls = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda *a, **k: calls.append(a))
    jid, rid, sid = _make_single_segment_cluster(client)
    r = client.post(f"/api/reviews/{rid}/segments/{sid}/skip")
    assert r.status_code == 200
    assert r.json()["cluster_closed"] is True and r.json()["job_done"] is True
    with get_session() as s:
        seg = s.get(Segment, sid)
        assert seg.speaker_source == "voice_skip" and seg.needs_review is False
        assert s.get(ReviewRequest, rid).status == "skipped"
        assert s.get(Job, jid).status == "processing"
    assert ("structure", "mnema.worker.tasks.run_structure", jid) in calls


def test_skip_segment_not_found_and_confirmed(client):
    jid, rid, s1, _s2 = _make_two_segment_cluster(client)
    assert client.post(f"/api/reviews/{rid}/segments/999999/skip").status_code == 404
    client.post(f"/api/reviews/{rid}", json={"employee_name": "Sidorov S. S."})
    assert client.post(f"/api/reviews/{rid}/segments/{s1}/skip").status_code == 409


def test_skip_excluded_segment_rejected(client):
    jid, rid, s1, _s2 = _make_two_segment_cluster(client)
    client.post(f"/api/reviews/{rid}/segments/{s1}/exclude")
    assert client.post(f"/api/reviews/{rid}/segments/{s1}/skip").status_code == 409


def test_skipped_segment_stays_in_steno_without_speaker(client):
    """Пропущенный фрагмент остаётся в стенограмме, но без имени и без
    кластерной метки («Нет говорящего»), в отличие от multi_voice."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    from sqlalchemy import select
    from mnema.worker import tasks
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    client.post(f"/api/reviews/{rid}/segments/{s2}/skip")
    p = tasks._job_paths(jid)
    tasks._write_steno(jid, p)
    steno = p["steno"].read_text(encoding="utf-8")
    assert "чужой" in steno and "Нет говорящего" in steno
    skip_line = [ln for ln in steno.splitlines() if "чужой" in ln][0]
    assert "Нет говорящего" in skip_line and "Голос" not in skip_line
    with get_session() as s:
        segs = s.scalars(select(Segment).where(
            Segment.job_id == jid, Segment.excluded.is_(False)
        ).order_by(Segment.t_start)).all()
    lines = tasks._transcript_lines(segs)
    assert "Нет говорящего" in lines and "чужой" in lines


def test_skipped_segment_disappears_from_reviews_cluster_page(client):
    """После «Пропустить» фрагмент уходит из карточки кластера на /reviews."""
    jid, rid, _s1, s2 = _make_two_segment_cluster(client)
    assert client.post(f"/api/reviews/{rid}/segments/{s2}/skip").status_code == 200
    page = client.get(f"/reviews?job_id={jid}").text
    assert "чужой" not in page
    assert "остался" in page


def _to_status(client, jid, chain):
    for st in chain:
        assert client.post(f"/api/jobs/{jid}/status",
                           json={"status": st}).status_code == 200


def test_rerun_llm_from_done_requeues_analysis(client, monkeypatch):
    """done -> rerun-llm: job возвращается в processing и ставится run_structure."""
    from mnema.core.db import get_session
    from mnema.core.models import SessionEvent
    enq = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda name, func, *a, **kw: enq.append((name, func, a)) or object())
    jid = client.post("/api/jobs", json={"meeting_id": "111222333"}).json()["id"]
    _to_status(client, jid, ["launching", "recording", "processing", "done"])
    r = client.post(f"/jobs/{jid}/rerun-llm")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "status": "processing"}
    assert enq == [("structure", "mnema.worker.tasks.run_structure", (jid,))]
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "processing"
    with get_session() as s:
        evs = s.scalars(__import__("sqlalchemy").select(SessionEvent)).all()
        assert any(e.event == "llm_rerun" for e in evs)


def test_rerun_llm_from_awaiting_llm(client, monkeypatch):
    enq = []
    monkeypatch.setattr("mnema.core.queue.enqueue_job",
                        lambda name, func, *a, **kw: enq.append((name, func, a)) or object())
    jid = client.post("/api/jobs", json={"meeting_id": "222333445"}).json()["id"]
    _to_status(client, jid, ["launching", "recording", "processing", "awaiting_llm"])
    r = client.post(f"/jobs/{jid}/rerun-llm")
    assert r.status_code == 200
    assert enq and enq[0][0] == "structure"


def test_rerun_llm_rejected_wrong_status(client):
    jid = client.post("/api/jobs", json={"meeting_id": "333444555"}).json()["id"]
    r = client.post(f"/jobs/{jid}/rerun-llm")  # scheduled
    assert r.status_code == 409


def test_rerun_llm_not_found(client):
    assert client.post("/jobs/999999/rerun-llm").status_code == 404


def test_done_detail_page_shows_rerun_button(client):
    jid = client.post("/api/jobs", json={"meeting_id": "444555666"}).json()["id"]
    _to_status(client, jid, ["launching", "recording", "processing", "done"])
    r = client.get(f"/jobs/{jid}")
    assert "Перезапустить анализ" in r.text
    assert "rerun-llm" in r.text


def test_running_detail_page_has_no_rerun_button(client):
    jid = client.post("/api/jobs", json={"meeting_id": "555666778"}).json()["id"]
    r = client.get(f"/jobs/{jid}")
    assert "Перезапустить анализ" not in r.text


# ---- protocol detail: source_ts + fresh names in export (FF: markdown fix) --

def _make_done_protocol(client, meeting_id):
    """Job done + Protocol с заранее записанным md (как из _build_protocol):
    в файле 'Голос SPEAKER_00', в БД имена уточнены."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Protocol, Segment
    jid = client.post("/api/jobs", json={"meeting_id": meeting_id,
                                         "topic": "Soveshchanie"}).json()["id"]
    _to_status(client, jid, ["launching", "recording", "processing", "done"])
    with get_session() as s:
        job = s.get(Job, jid)
        s.add_all([
            Segment(job_id=jid, speaker_id="SPEAKER_00", diar_label="SPEAKER_00",
                    t_start=125.0, t_end=130.0, text="pervaya replika",
                    speaker_name="Ivanov I. I.", speaker_source="voiceprint"),
            Segment(job_id=jid, speaker_id="SPEAKER_00", diar_label="SPEAKER_00",
                    t_start=3725.0, t_end=3730.0, text="vtoraya replika",
                    speaker_name="Ivanov I. I.", speaker_source="voiceprint"),
        ])
        proto = Protocol(job_id=jid, json_data={
            "topic": "Soveshchanie",
            "action_items": [{"task": "Sdelat X", "owner": "Ivanov I. I.",
                              "due": "piatnica", "source_ts": "01:02:05"}],
        })
        s.add(proto)
        s.flush()
        pid = proto.id
        md_path = Path(os.environ["DATA_DIR"]) / "protocols" / str(jid) / "protocol.md"
        md_path.parent.mkdir(parents=True, exist_ok=True)
        proto.md_path = str(md_path)
        s.commit()
    md_path.write_text("# Протокол: Soveshchanie\n\n## Стенограмма\n\n"
                       "`00:02:05` **Голос SPEAKER_00**: pervaya replika\n",
                       encoding="utf-8")
    return jid, pid, md_path


def test_protocol_md_download_serves_refreshed_file(client):
    _jid, pid, md_path = _make_done_protocol(client, "810810810")
    from mnema.core.protocol_md import refresh_protocol
    assert refresh_protocol(pid) is True
    r = client.get(f"/api/protocols/{pid}?format=md")
    assert r.status_code == 200
    assert "Ivanov I. I." in r.text
    assert "Голос SPEAKER_00" not in r.text
    # файл на диске тоже перезаписан refresh_protocol (PATCH, не GET)
    assert "Ivanov I. I." in md_path.read_text(encoding="utf-8")


def test_protocol_get_does_not_rewrite_file(client):
    _jid, pid, md_path = _make_done_protocol(client, "815815815")
    before = md_path.read_text(encoding="utf-8")
    r = client.get(f"/api/protocols/{pid}?format=md")
    assert r.status_code == 200
    assert md_path.read_text(encoding="utf-8") == before


def test_protocol_md_keeps_source_ts_with_names(client):
    _jid, pid, _md = _make_done_protocol(client, "820820820")
    from mnema.core.protocol_md import refresh_protocol
    refresh_protocol(pid)
    text = client.get(f"/api/protocols/{pid}?format=md").text
    assert "01:02:05" in text  # Source-колонка сохранена


def test_patch_segments_refreshes_protocol_md(client):
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    jid, pid, md_path = _make_done_protocol(client, "830830830")
    with get_session() as s:
        seg = s.scalars(__import__("sqlalchemy").select(Segment).where(
            Segment.job_id == jid)).first()
        sid = seg.id
    r = client.patch(f"/api/protocols/{pid}/segments",
                     json={"segments": [{"id": sid, "speaker_name": "Petrov P. P."}]})
    assert r.status_code == 200 and r.json()["updated"] >= 1
    txt = md_path.read_text(encoding="utf-8")
    assert "Petrov P. P." in txt
    assert "Голос SPEAKER_00" not in txt


def test_patch_segments_skips_bad_speaker_names(client):
    """dict/list/пустое имя и нецелый id — молча пропускаются, а не 500
    (InterfaceError/ArgumentError при бинде в String-колонку)."""
    from mnema.core.db import get_session
    from mnema.core.models import Segment
    jid, pid, _md = _make_done_protocol(client, "831831831")
    with get_session() as s:
        seg = s.scalars(__import__("sqlalchemy").select(Segment).where(
            Segment.job_id == jid)).first()
        sid = seg.id
    r = client.patch(f"/api/protocols/{pid}/segments", json={"segments": [
        {"id": sid, "speaker_name": {"evil": 1}},
        {"id": [1], "speaker_name": "X"},
        {"id": sid, "speaker_name": ""},
        {"id": sid, "speaker_name": 42},
    ]})
    assert r.status_code == 200 and r.json()["updated"] == 0
    r2 = client.patch(f"/api/protocols/{pid}/segments", json={"segments": [
        {"id": sid, "speaker_name": "Ivanov I."}]})
    assert r2.status_code == 200 and r2.json()["updated"] == 1


def test_protocol_detail_page_has_source_links_and_playat(client):
    _jid, pid, _md = _make_done_protocol(client, "840840841")
    r = client.get(f"/protocols/{pid}")
    assert r.status_code == 200
    assert "Основание" in r.text          # колонка Source в таблице задач
    assert "playAt(1,2,5)" in r.text     # ссылка source_ts 01:02:05
    assert "playAt(0,2,5)" in r.text     # ссылка на сегмент 125 с
    assert "playAt(1,2,5)" in r.text and "pervaya replika" in r.text


def test_protocol_detail_page_bad_source_ts_not_a_link(client):
    from mnema.core.db import get_session
    from mnema.core.models import Protocol
    _jid, pid, _md = _make_done_protocol(client, "850850850")
    with get_session() as s:
        p = s.get(Protocol, pid)
        data = dict(p.json_data)
        data["action_items"] = [{"task": "Y", "source_ts": "??"}]
        p.json_data = data
        s.commit()
    r = client.get(f"/protocols/{pid}")
    assert "??</a>" not in r.text  # не валидное время — не ссылка


def test_protocol_download_missing_still_404(client):
    assert client.get("/api/protocols/999999?format=md").status_code == 404


# ---- коалесценция: без пустых реплик и повторов одного голоса -----------

def _make_messy_protocol(client, meeting_id):
    """Protocol с артефактами: пустые сегменты + подряд идущие 'Голос 2'."""
    from mnema.core.db import get_session
    from mnema.core.models import Protocol, Segment
    jid = client.post("/api/jobs", json={"meeting_id": meeting_id,
                                         "topic": "Letuchka"}).json()["id"]
    _to_status(client, jid, ["launching", "recording", "processing", "done"])
    with get_session() as s:
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_01",
                      t_start=0.0, t_end=10.0, text="slovo"))
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_01", t_start=10.0, t_end=20.0,
                      text=""))  # ASR не распознал — пустая реплика
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_01", t_start=20.0, t_end=30.0,
                      text="eshcho slovo"))
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_02", t_start=30.0, t_end=40.0,
                      text="replika drugogo"))
        proto = Protocol(job_id=jid, json_data={"topic": "Letuchka"})
        s.add(proto)
        s.flush()
        pid = proto.id
        md_path = Path(os.environ["DATA_DIR"]) / "protocols" / str(jid) / "protocol.md"
        md_path.parent.mkdir(parents=True, exist_ok=True)
        proto.md_path = str(md_path)
        s.commit()
    from mnema.core.protocol_md import refresh_protocol
    refresh_protocol(pid)
    return jid, pid


def test_protocol_md_drops_empty_and_merges_same_speaker(client):
    _jid, pid = _make_messy_protocol(client, "860860860")
    text = client.get(f"/api/protocols/{pid}?format=md").text
    assert text.count("Голос SPEAKER_01") == 1  # было 2 непустые + 1 пустая
    assert "slovo eshcho slovo" in text         # склеена одна реплика
    assert "replika drugogo" in text


def test_protocol_page_drops_empty_and_merges_same_speaker(client):
    _jid, pid = _make_messy_protocol(client, "870870870")
    r = client.get(f"/protocols/{pid}")
    assert r.status_code == 200
    assert r.text.count("Голос SPEAKER_01") == 1
    assert "slovo eshcho slovo" in r.text


# ---- multi_voice: 'два голоса' вместо 'нужно уточнение' ------------------

def _make_two_voices_protocol(client, meeting_id):
    """Protocol с подтверждённым кластером + multi_voice фрагмент (как job 31:
    ответ оператора есть, но фрагмент с наложением двух голосов остаётся)."""
    from mnema.core.db import get_session
    from mnema.core.models import Protocol, Segment
    jid = client.post("/api/jobs", json={"meeting_id": meeting_id,
                                         "topic": "Planerka"}).json()["id"]
    _to_status(client, jid, ["launching", "recording", "processing", "done"])
    with get_session() as s:
        s.add(Segment(job_id=jid, speaker_id="SPEAKER_01", diar_label="SPEAKER_01",
                      t_start=0.0, t_end=10.0, text="fragment s dvumya golosami",
                      speaker_source="multi_voice", needs_review=True))
        proto = Protocol(job_id=jid, json_data={"topic": "Planerka"})
        s.add(proto)
        s.flush()
        pid = proto.id
        md_path = Path(os.environ["DATA_DIR"]) / "protocols" / str(jid) / "protocol.md"
        md_path.parent.mkdir(parents=True, exist_ok=True)
        proto.md_path = str(md_path)
        s.commit()
    from mnema.core.protocol_md import refresh_protocol
    refresh_protocol(pid)
    return jid, pid


def test_protocol_page_two_voices_badge_not_needs_review(client):
    _jid, pid = _make_two_voices_protocol(client, "880880880")
    r = client.get(f"/protocols/{pid}")
    assert r.status_code == 200
    assert "Два голоса в фрагменте" in r.text
    assert "Нужно уточнение" not in r.text


def test_protocol_md_two_voices_flag_not_trebuetsya_utochneniya(client):
    _jid, pid = _make_two_voices_protocol(client, "890890890")
    text = client.get(f"/api/protocols/{pid}?format=md").text
    assert "[два голоса]" in text
    assert "[треб.уточнения]" not in text


def _touch(tmp_path, jid, name):
    d = Path(tmp_path) / "jobs" / str(jid)
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(b"\x1a\x45\xdf\xa3" + b"webm-fake" * 10)
    return str(p)


def test_finished_rejects_path_outside_job_dir(client, tmp_path):
    """P1: /finished не должен регистрировать произвольные пути — иначе
    GET /audio отдаёт любой файл сервера."""
    jid = client.post("/api/jobs", json={"meeting_id": "551155112"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    outside = tmp_path / "secret.webm"
    outside.write_bytes(b"secret")
    r = client.post(f"/api/jobs/{jid}/finished",
                    json={"webm_path": str(outside), "sizes": {}})
    assert r.status_code == 400
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile
    from sqlalchemy import select
    with get_session() as s:
        assert s.scalars(select(AudioFile).where(AudioFile.job_id == jid)).all() == []
    assert client.get(f"/api/jobs/{jid}/audio?format=webm").status_code == 404


def test_audio_route_rejects_outside_path_from_db(client, tmp_path):
    """Защита в глубину: даже подложенная в БД AudioFile.path вне
    каталога job'а не отдаётся."""
    jid = client.post("/api/jobs", json={"meeting_id": "551155113"}).json()["id"]
    outside = tmp_path / "secret.wav"
    outside.write_bytes(b"secret")
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile
    with get_session() as s:
        s.add(AudioFile(job_id=jid, kind="wav", path=str(outside)))
        s.commit()
    assert client.get(f"/api/jobs/{jid}/audio?format=wav").status_code == 404


def test_finished_idempotent_no_duplicate_rows(client, tmp_path):
    """Повторный POST /finished (retry по сети) не даст 409 и не удвоит
    audio_files: второй ответ already=true, строк по каждому kind — одна."""
    jid = client.post("/api/jobs", json={"meeting_id": "551155111"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    webm = _touch(tmp_path, jid, "raw.webm")
    wav = _touch(tmp_path, jid, "meeting.wav")
    body = {"webm_path": webm, "wav_path": wav, "duration_s": 12.5, "sizes": {}}
    assert client.post(f"/api/jobs/{jid}/finished", json=body).status_code == 200
    r2 = client.post(f"/api/jobs/{jid}/finished", json=body)
    assert r2.status_code == 200 and r2.json().get("already") is True
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile
    from sqlalchemy import select
    with get_session() as s:
        rows = s.scalars(select(AudioFile).where(AudioFile.job_id == jid)).all()
        assert sorted(r.kind for r in rows) == ["wav", "webm"]


def test_finished_from_scheduled_recovers_audio(client, tmp_path):
    """Salvage до /status launching: сырые сегменты на диске есть, статус
    остался scheduled — finished не должен давать 500."""
    jid = client.post("/api/jobs", json={"meeting_id": "552255221"}).json()["id"]
    webm = _touch(tmp_path, jid, "raw-sched.webm")
    r = client.post(f"/api/jobs/{jid}/finished",
                    json={"webm_path": webm, "duration_s": 5.0, "sizes": {}})
    assert r.status_code == 200
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "processing"


def test_finished_posle_failed_vozvrashchaet_v_processing(client, tmp_path):
    """Salvage упавшей задачи: /finished из failed -> processing +
    событие recording_recovered (данные на диске — ASR пройдёт)."""
    jid = client.post("/api/jobs", json={"meeting_id": "552255222"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    client.post(f"/api/jobs/{jid}/status",
                json={"status": "failed", "fail_reason": "recording_lost"})
    webm = _touch(tmp_path, jid, "raw2.webm")
    r = client.post(f"/api/jobs/{jid}/finished",
                    json={"webm_path": webm, "duration_s": 30.0, "sizes": {}})
    assert r.status_code == 200
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "processing"
    events = [e["event"] for e in client.get(f"/api/jobs/{jid}").json()["events"]]
    assert "recording_recovered" in events


def test_finished_done_status_ne_vozvraschaet_v_processing(client, tmp_path):
    """Из done (не failed) — просто already:true, без transition."""
    jid = client.post("/api/jobs", json={"meeting_id": "553355333"}).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    webm = _touch(tmp_path, jid, "raw3.webm")
    client.post(f"/api/jobs/{jid}/finished",
                json={"webm_path": webm, "duration_s": 10.0, "sizes": {}})
    client.post(f"/api/jobs/{jid}/status", json={"status": "done"})
    r = client.post(f"/api/jobs/{jid}/finished",
                    json={"webm_path": webm, "duration_s": 10.0, "sizes": {}})
    assert r.status_code == 200 and r.json().get("already") is True
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "done"


def test_protocol_unknown_format_rejected(client):
    r = client.get("/api/protocols/1?format=bogus")
    assert r.status_code == 400


def test_import_ics_invalid_file_returns_400(client):
    r = client.post("/jobs/import-ics",
                    files={"file": ("bad.ics", b"not a calendar", "text/calendar")})
    assert r.status_code == 400


def test_alert_dedup_key_cannot_suppress_other_notifications(client):
    from mnema.core.db import get_session
    from mnema.core.models import Notification
    r = client.post("/api/alert", json={
        "subject": "Test", "body": "hello",
        "dedup_key": "confirm_end:1:1"})
    assert r.status_code == 200
    with get_session() as s:
        n = s.get(Notification, r.json()["queued"])
        assert n.dedup_key.startswith("alert:global:")


def test_status_attempts_not_written_on_invalid_transition(client):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = client.post("/api/jobs", json={"meeting_id": "9814832991"}).json()["id"]
    r = client.post(f"/api/jobs/{jid}/status",
                    json={"status": "done", "attempts": 7})
    assert r.status_code == 409
    with get_session() as s:
        assert s.get(Job, jid).join_attempts == 0


def test_jobs_list_supports_limit_and_offset(client):
    for mid in ("9814832901", "9814832902", "9814832903"):
        client.post("/api/jobs", json={"meeting_id": mid})
    r = client.get("/api/jobs?limit=1&offset=1")
    assert r.status_code == 200
    assert len(r.json()) == 1


def test_internal_token_is_separate_from_operator_token(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "ui-token")
    monkeypatch.setenv("INTERNAL_API_TOKEN", "bot-token")
    ui = {"X-API-Key": "ui-token"}
    bot = {"X-API-Key": "bot-token"}
    jid = client.post("/api/jobs", json={"meeting_id": "9814832888"},
                      headers=ui).json()["id"]
    assert client.get(f"/api/jobs/{jid}/join-info", headers=ui).status_code == 401
    assert client.get(f"/api/jobs/{jid}/join-info", headers=bot).status_code == 200
    assert client.get("/api/jobs", headers=bot).status_code == 401
    assert client.get("/api/jobs", headers=ui).status_code == 200


def test_serve_path_missing_file_404():
    """Аудит 12.2026: гонка stat/open — файл удалён (retention/delete_job)
    между проверкой is_file() и отдачей: раньше необработанный OSError=500."""
    from fastapi import HTTPException
    from mnema.api.media import serve_path
    with pytest.raises(HTTPException) as ei:
        serve_path(Path("/tmp/test-data/definitely-missing-999/audio.mp3"),
                   "audio/mpeg", None)
    assert ei.value.status_code == 404


# ---- аудит 12.2026: периметр и лимиты --------------------------------------

def test_non_ascii_token_header_401_not_500(client, monkeypatch):
    """compare_digest по str бросает TypeError на не-ASCII (заголовки
    декодируются latin-1): байты в X-API-Key давали 500 вместо 401.
    UTF-8 байты 'ы' приходят в ASGI scope как latin-1-строка U+00F3..."""
    monkeypatch.setenv("API_TOKEN", "sekrit-token")
    r = client.get("/api/jobs", headers={"X-API-Key": b"\xc3\xa9"})
    assert r.status_code == 401


def test_capabilities_force_is_throttled(client, monkeypatch):
    """Синхронные пробы 2×5 с не должны запускаться на каждый force=1:
    повторный force внутри окна троттлинга читает кеш (force=False)."""
    seen: list[bool] = []

    def fake(force: bool = False):
        seen.append(force)
        return {"asr": {"state": "not_configured"}}

    import mnema.api.health as h
    monkeypatch.setattr(h, "capability_status", fake)
    h._caps_last_force_ts[0] = 0.0  # окно троттлинга — с чистого листа
    assert client.get("/api/capabilities?force=1").status_code == 200
    assert client.get("/api/capabilities?force=1").status_code == 200
    assert seen == [True, False]


def test_patch_segments_rejects_oversize_list(client):
    _jid, pid, _md = _make_done_protocol(client, "832832832")
    r = client.patch(f"/api/protocols/{pid}/segments",
                     json={"segments": [{"id": 1, "speaker_name": "x"}] * 2001})
    assert r.status_code == 422


def test_patch_segments_bool_id_is_skipped(client):
    """bool — подкласс int: true читалось как id=1 и молча перемечало
    первый сегмент (аудит 12.2026)."""
    _jid, pid, _md = _make_done_protocol(client, "833833833")
    r = client.patch(f"/api/protocols/{pid}/segments",
                     json={"segments": [{"id": True,
                                         "speaker_name": "Petrov P. P."}]})
    assert r.status_code == 200 and r.json()["updated"] == 0


def test_audio_files_unique_job_kind(client):
    """Аудит 12.2026: гонка check-then-add закрыта уникальным индексом —
    второй INSERT того же kind даёт IntegrityError (не дубль строк)."""
    from sqlalchemy.exc import IntegrityError
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile, Job
    with get_session() as s:
        j = Job(topic="u", status="done")
        s.add(j)
        s.flush()
        jid = j.id
        s.add(AudioFile(job_id=jid, kind="webm", path="/a"))
        s.commit()
    with get_session() as s:
        s.add(AudioFile(job_id=jid, kind="webm", path="/b"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()


def test_cancel_maps_transition_race_and_missing(client, monkeypatch):
    """DELETE /api/jobs/{id}: TransitionRace — 409 (статус менялся всё
    время условного UPDATE), KeyError — 404 (встречу удалили): гонки,
    а не 500."""
    from mnema.api import jobs as jobs_routes
    from mnema.core.pipeline import TransitionRace
    jid = client.post("/api/jobs",
                      json={"meeting_id": "111222408"}).json()["id"]

    def race(_jid):
        raise TransitionRace("гонка статусов")
    monkeypatch.setattr(jobs_routes, "cancel_job", race)
    assert client.delete(f"/api/jobs/{jid}").status_code == 409

    def gone(_jid):
        raise KeyError(jid)
    monkeypatch.setattr(jobs_routes, "cancel_job", gone)
    assert client.delete(f"/api/jobs/{jid}").status_code == 404
