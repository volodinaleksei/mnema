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
    assert caps["llm"]["probe"]["checked_ts"]  # время проверки для дашборда
    assert caps["asr"]["state"] == "misconfigured"


def test_dashboard_shows_probe_result_not_just_configured(web):
    """Дашборд показывает фактический результат пробы (12.2026): «Не отвечает»
    вместо зелёного «Настроено» при недоступном сервисе."""
    web.get("/api/capabilities", params={"force": "1"})  # прогреваем кэш
    html = web.get("/").text
    assert 'class="badge failed" id="cap-llm-badge"' in html
    assert "Не отвечает" in html
    assert 'id="cap-llm-detail"' in html


def test_dashboard_check_times_use_unified_format(web):
    """Время проверок в «Состоянии сервисов» — единого вида ДД.ММ.ГГГГ ЧЧ:ММ
    с подписью «проверено» (как у почты и Zoom), без короткого toLocaleString."""
    import re
    web.get("/api/capabilities", params={"force": "1"})  # прогреваем кэш
    html = web.get("/").text
    m = re.search(r'id="cap-llm-detail">([^<]*)<', html)
    assert m is not None
    assert re.search(r" · проверено \d{2}\.\d{2}\.\d{4} \d{2}:\d{2}", m.group(1))
    # JS-обновление панели рисует то же время и ту же подпись
    assert "toLocaleString" not in html
    assert "' · проверено ' + ts" in html


def test_fmt_iso_local_filter(monkeypatch):
    """ISO-строка пробы -> локальное время единого вида; None/мусор не падают."""
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    from mnema.api.common import _fmt_iso_local
    assert _fmt_iso_local("2026-12-15T15:22:00+00:00") == "15.12.2026 18:22"
    assert _fmt_iso_local(None) == "—"
    assert _fmt_iso_local("not-a-date") == "not-a-date"


def test_dashboard_configured_but_unprobed_is_pending(web, monkeypatch):
    """Заданный URL без единой пробы — не зелёный, а нейтральное «Не проверено»."""
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.example/v1")
    from mnema.core import settings as st
    from mnema.core.capabilities import _cooldowns
    st.clear_cache()
    _cooldowns.clear()
    html = web.get("/").text
    assert 'class="badge pending" id="cap-llm-badge"' in html




def test_export_state_not_configured(monkeypatch):
    monkeypatch.delenv("EXPORT_DIR", raising=False)
    from mnema.core import settings as st
    from mnema.core.capabilities import export_state, _reset_export_state_cache
    st.clear_cache()
    _reset_export_state_cache()
    state = export_state()
    assert state["state"] == "not_configured"
    assert state["path"] is None


def test_export_state_missing_dir_is_misconfigured(monkeypatch, tmp_path):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "missing-share"))
    from mnema.core import settings as st
    from mnema.core.capabilities import export_state, _reset_export_state_cache
    st.clear_cache()
    _reset_export_state_cache()
    state = export_state()
    assert state["state"] == "misconfigured"
    assert "недоступен" in state["detail"]


def test_export_state_writable_without_marker_is_misconfigured(monkeypatch,
                                                               tmp_path):
    """Каталог есть и writable, но маркера нет — retention приостановлен."""
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setenv("EXPORT_DIR", str(share))
    from mnema.core import settings as st
    from mnema.core.capabilities import export_state, _reset_export_state_cache
    st.clear_cache()
    _reset_export_state_cache()
    state = export_state()
    assert state["state"] == "misconfigured"
    assert state["marker"] is False
    assert "маркера" in state["detail"]


def test_export_state_with_marker_is_configured(monkeypatch, tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    (share / ".mnema-export").write_text("")
    monkeypatch.setenv("EXPORT_DIR", str(share))
    from mnema.core import settings as st
    from mnema.core.capabilities import export_state, _reset_export_state_cache
    st.clear_cache()
    _reset_export_state_cache()
    state = export_state()
    assert state["state"] == "configured"
    assert state["marker"] is True


def test_export_state_cached_within_ttl(monkeypatch, tmp_path):
    """Аудит 12.2026: fs-stat по EXPORT_DIR не должен ходить на каждый
    /health (зависший CIFS вешал healthcheck) — в пределах TTL отдаётся
    закэшированное состояние, force=True проверяет заново."""
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setenv("EXPORT_DIR", str(share))
    from mnema.core import settings as st
    from mnema.core.capabilities import export_state, _reset_export_state_cache
    st.clear_cache()
    _reset_export_state_cache()
    first = export_state()
    assert first["state"] == "misconfigured"  # маркера ещё нет
    (share / ".mnema-export").write_text("")
    cached = export_state()  # в пределах TTL — старое состояние
    assert cached["state"] == "misconfigured"
    forced = export_state(force=True)
    assert forced["state"] == "configured"


def test_dashboard_shows_export_safety_row(web, monkeypatch, tmp_path):
    """Строка «Выгрузка в шару» видна и показывает fail-closed состояние."""
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setenv("EXPORT_DIR", str(share))
    from mnema.core import settings as st
    st.clear_cache()
    html = web.get("/").text
    assert "Выгрузка в шару (SMB)" in html
    assert 'class="badge failed" id="cap-export-badge"' in html
    assert "retention" in html

    (share / ".mnema-export").write_text("")
    # кэш export_state живёт 5 с (аудит 12.2026): тест эмулирует истечение TTL
    from mnema.core.capabilities import _reset_export_state_cache
    _reset_export_state_cache()
    html = web.get("/").text
    assert 'class="badge done" id="cap-export-badge"' in html


def test_health_capabilities_include_export(web):
    r = web.get("/health")
    # redis в тестах недоступен -> 503 degraded, но capabilities в теле есть
    assert r.status_code in (200, 503)
    assert "export" in r.json()["capabilities"]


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


def test_health_anonymous_stripped_when_api_token_set(web, monkeypatch):
    """Аудит 12.2026 (периметр): /health без токена отдаёт внутренности
    (capabilities, состояние Zoom-сессии). С заданным API_TOKEN анонимный
    запрос получает только status/queue (healthcheck compose не знает
    токен); с корректным X-API-Key — полный payload."""
    monkeypatch.setenv("API_TOKEN", "sekrit")
    r = web.get("/health")
    body = r.json()
    assert r.status_code in (200, 503)
    assert body["status"] in ("ok", "degraded")
    # урезанный payload: только status и queue (аудит 12.2026)
    assert set(body) == {"status", "queue"}
    r2 = web.get("/health", headers={"X-API-Key": "sekrit"})
    full = r2.json()
    assert "capabilities" in full and "zoom_session" in full


def test_health_full_payload_without_api_token(web, monkeypatch):
    # API_TOKEN не задан (open-режим): полный payload как раньше
    monkeypatch.delenv("API_TOKEN", raising=False)
    r = web.get("/health")
    assert "capabilities" in r.json()


def test_probe_auth_error_is_misconfigured(monkeypatch):
    from mnema.core import capabilities

    class Resp:
        status_code = 401

    monkeypatch.setattr(capabilities.httpx, "get",
                        lambda *a, **kw: Resp())
    ok, detail = capabilities._probe("http://llm.example/v1", "key")
    assert ok is False
    assert "401" in detail


def test_health_caches_redis_and_db_for_short_ttl(web, monkeypatch):
    import redis as _redis
    calls = {"ping": 0}

    def ping(self, *a, **k):
        calls["ping"] += 1
        return True

    monkeypatch.setattr(_redis.Redis, "ping", ping)
    assert web.get("/health").status_code == 200
    assert web.get("/health").status_code == 200
    assert calls["ping"] == 1


# --- P2-2: ссылки в письмах должны быть доступны извне ----------------------

@pytest.mark.parametrize("url", ["", "http://localhost:8000",
                                 "http://127.0.0.1:8000", "http://[::1]:8000"])
def test_public_links_misconfigured_for_local_url(monkeypatch, url):
    """SMTP настроен, а ссылка ведёт на localhost — оператор снаружи её не
    откроет; дефект должен быть виден в capabilities (P2-2)."""
    monkeypatch.setenv("SMTP_HOST", "smtp.example.ru")
    monkeypatch.setenv("MNEMA_PUBLIC_URL", url)
    from mnema.core.capabilities import public_links_state
    out = public_links_state()
    assert out["state"] == "misconfigured"
    assert "MNEMA_PUBLIC_URL" in out["detail"]


def test_public_links_configured_with_external_url(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.ru")
    monkeypatch.setenv("MNEMA_PUBLIC_URL", "https://mnema.example.ru")
    from mnema.core.capabilities import public_links_state
    out = public_links_state()
    assert out["state"] == "configured"
    assert out["detail"] is None


def test_public_links_not_configured_without_smtp(monkeypatch):
    from mnema.core.capabilities import public_links_state
    out = public_links_state(public_url="http://localhost:8000", smtp_host="")
    assert out["state"] == "not_configured"


def test_api_capabilities_reports_local_public_url(web, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.ru")
    monkeypatch.delenv("MNEMA_PUBLIC_URL", raising=False)
    links = web.get("/api/capabilities").json()["links"]
    assert links["state"] == "misconfigured"
    assert links["url"] == "http://localhost:8000"


def test_api_capabilities_accepts_external_public_url(web, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.ru")
    monkeypatch.setenv("MNEMA_PUBLIC_URL", "https://mnema.example.ru")
    links = web.get("/api/capabilities").json()["links"]
    assert links["state"] == "configured"


def test_health_includes_links_capability(web, monkeypatch):
    monkeypatch.delenv("API_TOKEN", raising=False)
    payload = web.get("/health").json()
    assert "links" in payload["capabilities"]


def test_export_state_in_progress_returns_pending_without_fs(monkeypatch):
    """Аудит 12.2026: холодный кэш + уже идущий refresh (завис на CIFS) —
    второй запрос не вызывает _export_state_uncached синхронно, а получает
    pending (не плодит зависшие потоки и не вешает /health)."""
    from mnema.core import capabilities as caps
    from mnema.core import settings as st
    st.clear_cache()
    caps._reset_export_state_cache()
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise AssertionError("uncached не должен вызываться при чужом refresh")

    monkeypatch.setattr(caps, "_export_state_uncached", boom)
    caps._export_refresh_lock.acquire()
    try:
        state = caps.export_state()
    finally:
        caps._export_refresh_lock.release()
        caps._reset_export_state_cache()
        st.clear_cache()
    assert state["state"] == "pending"
    assert calls["n"] == 0


def test_export_state_hung_refresh_times_out_to_pending(monkeypatch):
    """Зависший refresh (CIFS) не блокирует вызов дольше таймаута: пока
    проверка не завершилась — pending; после завершения кэш обновляется."""
    import threading
    import time
    from mnema.core import capabilities as caps
    from mnema.core import settings as st
    monkeypatch.setenv("EXPORT_DIR", "/tmp/hung-export")
    st.clear_cache()
    caps._reset_export_state_cache()
    started = threading.Event()
    release = threading.Event()

    def slow():
        started.set()
        release.wait(2.0)
        return {"state": "configured", "path": "/tmp/hung-export",
                "marker": True, "detail": None}

    monkeypatch.setattr(caps, "_export_state_uncached", slow)
    monkeypatch.setattr(caps, "_EXPORT_STATE_WAIT_S", 0.05)
    try:
        t0 = time.monotonic()
        state = caps.export_state()
        assert state["state"] == "pending"
        assert time.monotonic() - t0 < 0.5
        assert started.wait(1.0)
        release.set()
        deadline = time.monotonic() + 2.0
        while caps._export_refresh_lock.locked() and \
                time.monotonic() < deadline:
            time.sleep(0.01)
        state2 = caps.export_state()
        assert state2["state"] == "configured"
    finally:
        release.set()
        caps._reset_export_state_cache()
        st.clear_cache()


def test_dashboard_export_pending_badge(web, monkeypatch):
    """Пока export_state в pending, дашборд показывает нейтральный бейдж,
    а не «Небезопасна»."""
    from mnema.core import capabilities as caps
    from mnema.core import settings as st
    st.clear_cache()
    caps._reset_export_state_cache()
    caps._export_refresh_lock.acquire()
    try:
        html = web.get("/").text
    finally:
        caps._export_refresh_lock.release()
        caps._reset_export_state_cache()
        st.clear_cache()
    assert 'class="badge pending" id="cap-export-badge"' in html
    assert "Не проверено" in html
