"""Тесты llm_budget / _budget_exceeded (аудит 12.2026).

Бюджет защищает job от зависания сверх RQ default_timeout (SIGKILL посреди
обработки). Раньше ContextVar-механизм не был покрыт ни одним тестом.
"""
import contextvars
import time

from mnema.core.llm_client import _budget_exceeded, _deadline, llm_budget


def test_no_budget_set_means_not_exceeded():
    # вне llm_budget дедлайна нет — не блокируем
    assert _budget_exceeded() is False


def test_budget_not_exceeded_within_window():
    with llm_budget(60):
        assert _budget_exceeded() is False


def test_budget_expires_after_deadline(monkeypatch):
    fake = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake["t"])
    with llm_budget(10):
        assert _budget_exceeded() is False
        fake["t"] += 11  # время вышло
        assert _budget_exceeded() is True


def test_nested_budget_does_not_extend_deadline():
    """Вложенный блок с большим запасом НЕ продлевает тотальный дедлайн."""
    with llm_budget(10):
        outer = _deadline.get()
        with llm_budget(9999):
            inner = _deadline.get()
            assert inner == outer  # самый ранний дедлайн сохранён
        assert _deadline.get() == outer
    assert _deadline.get() is None


def test_budget_restores_previous_deadline():
    # уже установленный внешний дедлайн восстанавливается после выхода
    token = _deadline.set(12345.0)
    try:
        with llm_budget(60):
            assert _deadline.get() == 12345.0  # prev приоритетнее seconds
        assert _deadline.get() == 12345.0
    finally:
        _deadline.reset(token)


def test_budget_is_isolated_per_context():
    """ContextVar: дедлайн не утекает в другой task-контекст."""
    results = {}

    def worker():
        with llm_budget(5):
            results["inner"] = _budget_exceeded()
        results["after"] = _budget_exceeded()

    ctx = contextvars.copy_context()
    ctx.run(worker)
    assert results == {"inner": False, "after": False}
    assert _budget_exceeded() is False
