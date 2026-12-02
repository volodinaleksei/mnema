"""reschedule_cron_jobs: смена SESSION_HEALTHCRON/ALERT_DIGEST_CRON через
настройки без рестарта api (аудит 12.2026 — механизм не покрывался тестами).
"""
import os

import pytest

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-cron.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

import mnema.core.scheduler as sch  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_scheduler(monkeypatch):
    """Свой BackgroundScheduler на каждый тест, без старта."""
    from apscheduler.schedulers.background import BackgroundScheduler
    from mnema.core.tz import app_tz
    s = BackgroundScheduler(timezone=app_tz())
    monkeypatch.setattr(sch, "_scheduler", s)
    yield s
    if s.running:
        s.shutdown(wait=False)


@pytest.fixture()
def cron_specs(monkeypatch):
    """Подменяет settings.get для двух cron-ключей (остальное — как было)."""
    calls = {}

    def set_specs(**kwargs):
        calls.update(kwargs)
        real_get = sch.settings.get

        def fake_get(key, default=None, *a, **k):
            if key in calls:
                return calls[key]
            return real_get(key, default, *a, **k)
        monkeypatch.setattr(sch.settings, "get", fake_get)
    return set_specs


def test_default_cron_registers_both_jobs(fresh_scheduler):
    sch.reschedule_cron_jobs()
    ids = {j.id for j in fresh_scheduler.get_jobs()}
    assert ids == {"session_health", "alert_digest"}


def test_custom_spec_changes_trigger(fresh_scheduler, cron_specs):
    cron_specs(SESSION_HEALTHCRON="*/5 * * * *")
    sch.reschedule_cron_jobs()
    jobs = {j.id: j for j in fresh_scheduler.get_jobs()}
    assert "*/5" in str(jobs["session_health"].trigger)
    # alert_digest не тронут (дефолт 09:00)
    assert "9" in str(jobs["alert_digest"].trigger)


def test_empty_spec_removes_job(fresh_scheduler, cron_specs):
    cron_specs(ALERT_DIGEST_CRON="")
    sch.reschedule_cron_jobs()
    ids = {j.id for j in fresh_scheduler.get_jobs()}
    assert "session_health" in ids
    assert "alert_digest" not in ids


def test_reschedule_twice_does_not_duplicate(fresh_scheduler, cron_specs):
    cron_specs(SESSION_HEALTHCRON="0 9 * * *")
    sch.reschedule_cron_jobs()
    sch.reschedule_cron_jobs()
    jobs = [j.id for j in fresh_scheduler.get_jobs()
            if j.id == "session_health"]
    assert len(jobs) == 1
