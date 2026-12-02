"""/health без синхронных внешних probe; /api/capabilities — свежие пробы
(аудит 12.2026: probe 2×5 с на каждый healthcheck-интервал → api уходил
в unhealthy при живой БД и очереди).
"""
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-cap.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

UNREACHABLE = "http://127.0.0.1:1"  # заведомо мёртвый порт


@pytest.fixture()
def web(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("LLM_BASE_URL", UNREACHABLE)
    monkeypatch.setenv("ASR_BASE_URL", UNREACHABLE)
    from mnema.core import settings as st
    from mnema.core.capabilities import _cooldowns
    st.clear_cache()
    _cooldowns.clear()
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c
    _cooldowns.clear()
    st.clear_cache()


def test_health_does_not_probe_externally(web, monkeypatch):
    from mnema.core import capabilities as caps_mod
    probes = {"n": 0}

    def spy(*a, **k):
        probes["n"] += 1
        return False, "spied"
    monkeypatch.setattr(caps_mod, "_probe", spy)
    r = web.get("/health")
    assert r.status_code in (200, 503)  # degraded: redis в тестах недоступен
    caps = r.json()["capabilities"]
    # probe не выполнялся: состояние из env (configured), сеть не тронута
    assert probes["n"] == 0
    assert caps["llm"]["state"] == "configured"
    assert caps["asr"]["state"] == "configured"


def test_api_capabilities_probes_on_demand(web):
    r = web.get("/api/capabilities", params={"force": "1"})
    assert r.status_code == 200
    caps = r.json()
    # проба по заведомо мёртвому URL -> misconfigured с деталью ошибки
    assert caps["llm"]["state"] == "misconfigured"
    assert caps["llm"]["probe"]["ok"] is False
    assert caps["asr"]["state"] == "misconfigured"


def test_health_shows_last_cached_probe_after_api_call(web):
    # после явной пробы /health показывает её результат, но сеть не дёргает
    web.get("/api/capabilities", params={"force": "1"})
    from mnema.core import capabilities as caps_mod
    probes = {"n": 0}
    monkeypatch = None
    orig = caps_mod._probe

    def spy(*a, **k):
        probes["n"] += 1
        return orig(*a, **k)
    caps_mod._probe = spy
    try:
        r = web.get("/health")
        caps = r.json()["capabilities"]
        assert caps["llm"]["state"] == "misconfigured"  # из кэша
        assert probes["n"] == 0  # новых проб нет
    finally:
        caps_mod._probe = orig


def test_capabilities_probe_false_uses_cache_not_network(monkeypatch):
    from mnema.core import capabilities as caps_mod
    from mnema.core import settings as st
    monkeypatch.setenv("LLM_BASE_URL", UNREACHABLE)
    monkeypatch.setenv("ASR_BASE_URL", UNREACHABLE)
    st.clear_cache()
    caps_mod._cooldowns.clear()
    probes = {"n": 0}

    def spy(*a, **k):
        probes["n"] += 1
        return False, "spied"
    monkeypatch.setattr(caps_mod, "_probe", spy)
    out = caps_mod.capability_status(probe=False)
    assert probes["n"] == 0
    assert out["llm"]["state"] == "configured"
    # флаг force без probe=False всё ещё пробует сеть
    out = caps_mod.capability_status(force=True)
    assert probes["n"] >= 1
    assert out["llm"]["state"] == "misconfigured"
    caps_mod._cooldowns.clear()
    st.clear_cache()
