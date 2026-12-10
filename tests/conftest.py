"""Общие тестовые условия (аудит 12.2026).

1. Канонические env задаются ЗДЕСЬ: conftest импортируется раньше всех
   модулей, поэтому setdefault в тестовых модулях больше не устраивает
   «лотерею порядка коллекции» (кто первый по алфавиту — тот и победил).
   Значения совпадают с прежними фактически победившими.
2. Изоляция фоновых потоков и планировщика (bg_thread_isolation) — из
   коммита 0586a63; сохранена без изменений.
"""
import os
import threading

import pytest

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ.setdefault("APP_TZ", "Europe/Moscow")


@pytest.fixture(autouse=True)
def redis_is_unreachable(monkeypatch):
    """Redis в тестах недоступен намеренно (AGENTS.md): enqueue/stop —
    no-op. Но порт 6399 «заведомо пуст» только на чистой машине: левый
    redis-server на нём (найден при аудите 12.2026, работал с сентября,
    бинд 0.0.0.0) делал постановку в очередь реальной и тесты зависели
    от состояния хоста. Если REDIS_URL не переопределён тестом (dedupe/
    llm_gate поднимают собственный redis на отдельных портах), форсируем
    мёртвый порт: connection refused мгновенный, без таймаутов. Тесты,
    которым нужен redis, подменяют redis.Redis фейком или свой URL —
    их это не касается."""
    from mnema.core import queue as queue_mod
    real_url = queue_mod.redis_url

    def _safe_url() -> str:
        url = real_url()
        if "127.0.0.1:6399" in url or "localhost:6399" in url:
            return "redis://127.0.0.1:1/0"
        return url

    monkeypatch.setattr(queue_mod, "redis_url", _safe_url)


@pytest.fixture(autouse=True)
def settings_cache_isolation():
    """In-memory БД у каждого теста своя, а кэш overlay — на процесс.
    Без сброса настройки из предыдущего теста протекали бы в следующий."""
    from mnema.core import settings
    settings.clear_cache()
    yield
    settings.clear_cache()


@pytest.fixture(autouse=True)
def login_rate_limit_isolation():
    """Лимитер входов (P3-2) — состояние процесса: неудачные попытки из
    одного теста не должны блокировать вход в следующем."""
    from mnema.api import auth
    auth.reset_login_rate_limit()
    yield
    auth.reset_login_rate_limit()


@pytest.fixture(autouse=True)
def llm_env_clean():
    saved = {k: os.environ.get(k) for k in
             ("LLM_BASE_URL", "LLM_MODEL", "ASR_BASE_URL", "ASR_MODEL")}
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(autouse=True)
def bg_thread_isolation(request, monkeypatch):
    """In-memory SQLite + StaticPool — одно соединение на все сессии и потоки.
    Демон-поток notify-dispatch (из POST /confirm-end, /api/alert) и
    launch-retry APScheduler открывают свои сессии на том же соединении;
    их close/rollback откатывает общую транзакцию и теряет ещё не
    закоммиченные UPDATE теста (flaky test_confirm_link_expires).

    В API-тестах (фикстура client) фоновая отправка писем отключена —
    письма остаются pending, тесты проверяют саму очередь. После каждого
    теста останавливаем scheduler-синглтон со всеми его job: launch-retry
    прошлых тестов не должны стрелять в БД следующего теста.
    """
    if "client" in request.fixturenames:
        from mnema.core.notify import NotifyService
        monkeypatch.setattr(NotifyService, "dispatch_pending_async",
                            lambda self, limit=5: None)
    yield
    for t in threading.enumerate():
        if t.name == "notify-dispatch" and t.is_alive():
            t.join(timeout=5)
    from mnema.core import scheduler
    sch = scheduler._scheduler
    if sch is not None:
        try:
            sch.remove_all_jobs()
        except Exception:  # noqa: BLE001 — teardown не должен падать
            pass
        if sch.running:
            sch.shutdown(wait=True)


@pytest.fixture(autouse=True)
def _reset_engine_after_test():
    """После теста глобальный движок БД сбрасывается (аудит 12.2026):
    следующий тест без собственного движка не увидит чужих данных.
    set_engine_for_test — глобальная переменная модуля mnema.core.db."""
    yield
    from mnema.core.db import set_engine_for_test
    set_engine_for_test(None)
