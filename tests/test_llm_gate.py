"""Тесты эксклюзивного замка LLM (один анализ за раз, FIFO-очередь) и
параметра размышлений (think=false по умолчанию, fallback при ответе).

Замок тестируется на живом redis-server (Lua eval): эпизодический процесс
на свободном порту, skip если redis-server недоступен. Без redis (заведомо
пустой порт) llm_turn — no-op, что тоже проверяется.
"""
import os
import shutil
import subprocess
import threading
import time

import pytest

os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive-gate")
os.environ.setdefault("DATA_DIR", "/tmp/test-data-gate")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-gate.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет

REDIS_BIN = shutil.which("redis-server")
GATE_PORT = 6398


@pytest.fixture()
def gate_env(monkeypatch):
    """Живой redis + короткий poll для быстрых тестов."""
    if REDIS_BIN is None:
        pytest.skip("redis-server недоступен")
    proc = subprocess.Popen(
        [REDIS_BIN, "--port", str(GATE_PORT), "--save", "",
         "--appendonly", "no"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        from redis import Redis
        r = Redis(port=GATE_PORT)
        for _ in range(100):
            try:
                r.ping()
                break
            except Exception:
                time.sleep(0.05)
        else:
            pytest.skip("redis-server не поднялся")
        r.flushdb()
        monkeypatch.setenv("REDIS_URL", f"redis://127.0.0.1:{GATE_PORT}/0")
        monkeypatch.setenv("LLM_LOCK_POLL_S", "0.05")
        monkeypatch.setenv("LLM_LOCK_WAIT_TIMEOUT_S", "10")
        yield r
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def _active(r):
    return r.execute_command("EXISTS", "mnema:llm:current") == 1


# ------------------------------------------------------------------ замок
def test_turn_without_redis_is_noop(monkeypatch):
    # заведомо свободный порт (6399 в этой среде жив: случайный redis-server)
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6501/0")
    from mnema.core.llm_gate import llm_turn
    with llm_turn():  # не поднимает исключений, не блокирует
        pass


def test_turn_exclusive_and_released(gate_env):
    from mnema.core.llm_gate import llm_turn
    r = gate_env
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with llm_turn():
            entered.set()
            release.wait(timeout=5)

    t = threading.Thread(target=holder)
    t.start()
    assert entered.wait(timeout=5)
    assert _active(r), "token занят пока владелец внутри блока"
    release.set()
    t.join(timeout=5)
    assert not _active(r), "token отпущен при выходе"


def test_turn_mutual_exclusion_many_threads(gate_env):
    """Одновременно внутри блока — ровно один (max concurrence == 1)."""
    from mnema.core.llm_gate import llm_turn
    r = gate_env
    done = []
    errs = []
    state = {"active": 0, "max": 0}
    lk = threading.Lock()

    def worker():
        try:
            with llm_turn():
                with lk:
                    state["active"] += 1
                    state["max"] = max(state["max"], state["active"])
                time.sleep(0.08)
                with lk:
                    state["active"] -= 1
            done.append(1)
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=worker) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    assert not errs, errs
    assert len(done) == 5
    assert state["max"] == 1
    assert r.llen("mnema:llm:queue") == 0


def test_turn_fifo_order(gate_env):
    """Кто раньше занял очередь — тот раньше получит token."""
    from mnema.core.llm_gate import llm_turn
    entered = threading.Event()
    release = threading.Event()
    order = []
    lk = threading.Lock()

    def holder():
        with llm_turn():
            entered.set()
            release.wait(timeout=10)

    def waiter(idx):
        with llm_turn():
            with lk:
                order.append(idx)

    th = threading.Thread(target=holder)
    th.start()
    assert entered.wait(timeout=5)
    ws = []
    QUEUE_KEY = "mnema:llm:queue"
    for i in range(3):
        t = threading.Thread(target=waiter, args=(i,))
        t.start()
        ws.append(t)
        # детерминизм вместо sleep(0.3): ждём, пока билет потока реально
        # окажется в redis-очереди (каждый waiter делает ровно один rpush)
        for _ in range(200):
            if gate_env.llen(QUEUE_KEY) >= i + 1:
                break
            time.sleep(0.01)
        else:
            pytest.fail(f"waiter {i} не встал в очередь за 2 c")
    release.set()
    for t in ws + [th]:
        t.join(timeout=20)
    assert order == [0, 1, 2]


def test_turn_wait_timeout(gate_env, monkeypatch):
    from redis import Redis
    from mnema.core.llm_gate import CURRENT_KEY, LLMGateTimeout, llm_turn
    gate_env.set(CURRENT_KEY, "chuzhoy-bilet", ex=60)
    monkeypatch.setenv("LLM_LOCK_WAIT_TIMEOUT_S", "0.2")
    with pytest.raises(LLMGateTimeout):
        with llm_turn():
            pass


def test_turn_releases_ticket_of_dead_waiter(gate_env):
    """Билет без живого heartbeat выметается из очереди (нет голодания)."""
    from mnema.core.llm_gate import QUEUE_KEY, llm_turn
    r = gate_env
    r.rpush(QUEUE_KEY, "mertvyy-bilet")  # без hb-ключа
    with llm_turn():  # должен пройти, а не ждать непроходного
        pass
    assert r.lrange(QUEUE_KEY, 0, -1) == []


def test_turn_release_on_exception(gate_env):
    from mnema.core.llm_gate import QUEUE_KEY, llm_turn
    r = gate_env
    with pytest.raises(RuntimeError):
        with llm_turn():
            raise RuntimeError("job упал")
    assert not _active(r)
    assert r.llen(QUEUE_KEY) == 0


def test_turn_requeues_ticket_pruned_while_paused(gate_env):
    """Аудит 12.2026: билет, выметенный чужим prune пока ожидающий стоял
    дольше heartbeat TTL, возвращается в очередь — CLAIM проходит после
    освобождения владельца, а не висит до таймаута."""
    from mnema.core.llm_gate import QUEUE_KEY, llm_turn
    r = gate_env
    entered = threading.Event()
    release = threading.Event()
    got = threading.Event()

    def holder():
        with llm_turn():
            entered.set()
            release.wait(timeout=10)

    def waiter():
        with llm_turn():
            got.set()

    th = threading.Thread(target=holder)
    th.start()
    assert entered.wait(timeout=5)
    tw = threading.Thread(target=waiter)
    tw.start()
    for _ in range(200):  # ждём, пока билет ожидающего окажется в очереди
        if r.llen(QUEUE_KEY) >= 1:
            break
        time.sleep(0.01)
    else:
        pytest.fail("waiter не встал в очередь за 2 c")
    ticket = r.lindex(QUEUE_KEY, 0).decode()
    # Симуляция: ожидающий приостановлен дольше HB TTL, чужой prune
    # выметает его билет (heartbeat мёртв).
    r.delete("mnema:llm:hb:" + ticket)
    r.lrem(QUEUE_KEY, 0, ticket)
    release.set()
    th.join(timeout=5)
    tw.join(timeout=15)
    assert not tw.is_alive()
    assert got.is_set(), "ожидающий не получил токен после re-queue"
    assert r.lrange(QUEUE_KEY, 0, -1) == []


# ------------------------------------------------------------------ think
@pytest.fixture(autouse=True)
def _think_flag_clean(monkeypatch):
    import mnema.core.llm_client as lc
    monkeypatch.setattr(lc, "_THINK_REJECTED", False)
    monkeypatch.setattr(lc, "_OLLAMA_NATIVE", None)


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {"choices": [{"message": {"content": "{}"}}]}
        self.text = text

    def json(self):
        return self._payload


def test_think_false_by_default(monkeypatch):
    sent = []

    def fake_post(payload):
        sent.append(dict(payload))
        return _Resp()

    monkeypatch.setattr("mnema.core.llm_client._post_chat", fake_post)
    monkeypatch.delenv("LLM_THINKING", raising=False)
    from mnema.core.llm_client import _chat
    _chat([{"role": "user", "content": "x"}], retries=0)
    assert sent[0]["think"] is False
    assert sent[0]["thinking"]["type"] == "disabled"


def test_think_on_when_env_enabled(monkeypatch):
    sent = []

    def fake_post(payload):
        sent.append(dict(payload))
        return _Resp()

    monkeypatch.setattr("mnema.core.llm_client._post_chat", fake_post)
    monkeypatch.setenv("LLM_THINKING", "on")
    from mnema.core.llm_client import _chat
    _chat([{"role": "user", "content": "x"}], retries=0)
    assert sent[0]["think"] is True
    assert sent[0]["thinking"]["type"] == "enabled"


def test_think_rejected_fallback_once(monkeypatch):
    """400 'Unknown field think' -> повтор без поля think, дальше без него."""
    sent = []

    def fake_post(payload):
        sent.append(dict(payload))
        if "think" in payload:
            return _Resp(400, text="unknown field 'think' in request")
        return _Resp(payload={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr("mnema.core.llm_client._post_chat", fake_post)
    monkeypatch.delenv("LLM_THINKING", raising=False)
    import mnema.core.llm_client as lc
    assert lc._chat([{"role": "user", "content": "x"}], retries=1) == "ok"
    assert "think" not in sent[-1]
    # второй запрос уже без think (флаг запомнен)
    assert lc._chat([{"role": "user", "content": "y"}], retries=0) == "ok"
    assert "think" not in sent[-1]


def test_max_tokens_in_payload_and_zero_off(monkeypatch):
    sent = []

    def fake_post(payload):
        sent.append(dict(payload))
        return _Resp()

    monkeypatch.setattr("mnema.core.llm_client._post_chat", fake_post)
    from mnema.core.llm_client import _chat
    _chat([{"role": "user", "content": "x"}], retries=0)
    assert sent[0]["max_tokens"] == 16000
    assert sent[0]["num_predict"] == 16000
    monkeypatch.setenv("LLM_MAX_TOKENS", "0")  # 0 = поля не передаются
    _chat([{"role": "user", "content": "y"}], retries=0)
    assert "max_tokens" not in sent[-1] and "num_predict" not in sent[-1]


def test_http_error_still_raises(monkeypatch):
    def fake_post(payload):
        return _Resp(500, text="boom")

    monkeypatch.setattr("mnema.core.llm_client._post_chat", fake_post)
    from mnema.core.llm_client import LLMError, _chat
    with pytest.raises(LLMError, match="500"):
        _chat([{"role": "user", "content": "x"}], retries=0)


@pytest.mark.parametrize("status", [401, 403, 404])
def test_chat_does_not_retry_fatal_http(monkeypatch, status):
    """Аудит 12.2026: 401/403/404 (ключ/модель/endpoint) — фатально:
    один запрос, без ретраев (каждый ретрай ждёт LLM-замок до часа)."""
    calls = []

    def fake_post(payload):
        calls.append(payload)
        return _Resp(status, text="denied")

    monkeypatch.setattr("mnema.core.llm_client._post_chat", fake_post)
    from mnema.core.llm_client import LLMError, LLMFatalError, _chat
    with pytest.raises(LLMFatalError, match=str(status)):
        _chat([{"role": "user", "content": "x"}], retries=2)
    assert len(calls) == 1
    # LLMFatalError — потомок LLMError: существующие обработчики
    # (awaiting_llm и т.п.) продолжают его ловить.
    assert issubclass(LLMFatalError, LLMError)


def test_chat_retries_retryable_http(monkeypatch):
    """429/5xx остаются ретраибельными (повтор после backoff)."""
    calls = []

    def fake_post(payload):
        calls.append(payload)
        if len(calls) == 1:
            return _Resp(429, text="slow down")
        return _Resp(payload={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr("mnema.core.llm_client._post_chat", fake_post)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    from mnema.core.llm_client import _chat
    assert _chat([{"role": "user", "content": "x"}], retries=1) == "ok"
    assert len(calls) == 2


def test_native_ollama_route_and_unwrap(monkeypatch):
    """Ollama (отвечает /api/tags) -> родной /api/chat с think/options;
    ответ развертывается в OpenAI-форму; /v1 не трогается."""
    import mnema.core.llm_client as lc

    calls = []

    def fake_get(url, **kw):
        calls.append(("GET", url))

        class R:
            status_code = 200
        return R()

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(("POST", url, json))

        class R:
            status_code = 200
            text = ""

            def json(self):
                return {"message": {"role": "assistant", "content": "{}"},
                        "done_reason": "stop"}
        return R()

    monkeypatch.setenv("LLM_BASE_URL", "http://ollama.test:11434/v1")
    monkeypatch.setattr(lc.httpx, "get", fake_get)
    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = lc._post_chat({"model": "m", "messages": [{"role": "user", "content": "x"}],
                       "temperature": 0.1, "max_tokens": 8000, "num_predict": 8000,
                       "think": False, "thinking": {"type": "disabled"}})
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "{}"
    posts = [c for c in calls if c[0] == "POST"]
    assert len(posts) == 1
    assert posts[0][1] == "http://ollama.test:11434/api/chat"
    body = posts[0][2]
    assert body["think"] is False and "thinking" not in body
    assert "num_predict" not in body and "max_tokens" not in body
    assert body["options"] == {"temperature": 0.1, "num_predict": 8000}
    assert body["stream"] is False


def test_non_ollama_server_uses_openai_endpoint(monkeypatch):
    import mnema.core.llm_client as lc

    calls = []

    def fake_get(url, **kw):
        calls.append(("GET", url))

        class R:
            status_code = 404
        return R()

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(("POST", url, json))

        class R:
            status_code = 200
            text = ""

            def json(self):
                return {"choices": [{"message": {"content": "ok"}}]}
        return R()

    monkeypatch.setenv("LLM_BASE_URL", "http://openai.test/v1")
    monkeypatch.setattr(lc.httpx, "get", fake_get)
    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = lc._post_chat({"model": "m", "messages": []})
    assert r.json()["choices"][0]["message"]["content"] == "ok"
    assert [c for c in calls if c[0] == "POST"][0][1] == "http://openai.test/v1/chat/completions"


def test_post_chat_wraps_gate(monkeypatch):
    """LLMGateTimeout -> LLMError (конвейер: awaiting_llm, а не падение)."""
    from contextlib import contextmanager

    from mnema.core import llm_gate
    import mnema.core.llm_client as lc

    @contextmanager
    def failing_turn():
        raise llm_gate.LLMGateTimeout("ждал долго")
        yield

    monkeypatch.setattr(llm_gate, "llm_turn", failing_turn)
    monkeypatch.setenv("LLM_BASE_URL", "http://example.invalid/v1")
    with pytest.raises(lc.LLMError, match="ждал долго"):
        lc._post_chat({"model": "m", "messages": []})


def test_heartbeat_ttl_scales_with_poll(monkeypatch):
    from mnema.core import llm_gate, settings
    monkeypatch.setenv("LLM_LOCK_POLL_S", "60")
    settings.clear_cache()
    assert llm_gate._hb_ttl_s() >= 180
