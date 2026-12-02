import os
import threading

import pytest


@pytest.fixture(autouse=True)
def settings_cache_isolation():
    """In-memory БД у каждого теста своя, а кэш overlay — на процесс.
    Без сброса настройки из предыдущего теста протекали бы в следующий."""
    from mnema.core import settings
    settings.clear_cache()
    yield
    settings.clear_cache()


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
