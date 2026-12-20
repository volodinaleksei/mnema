"""Тесты часовых поясов: хранение UTC, ввод/отображение — Europe/Moscow."""
import datetime as dt

import pytest

from mnema.core.tz import (app_tz, app_tz_label, fmt_local, local_to_utc,
                           local_utc_offset, now_local_input, to_local)


@pytest.fixture(autouse=True)
def _msk(monkeypatch):
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")


def test_to_local_naive_utc_becomes_msk():
    naive = dt.datetime(2026, 9, 23, 13, 0)  # как SQLite отдаёт UTC
    local = to_local(naive)
    assert local.hour == 16
    assert local.utcoffset() == dt.timedelta(hours=3)


def test_to_local_aware_utc_becomes_msk():
    aware = dt.datetime(2026, 9, 23, 13, 0, tzinfo=dt.timezone.utc)
    assert to_local(aware).strftime("%H:%M") == "16:00"


def test_to_local_none():
    assert to_local(None) is None


def test_local_to_utc_naive_is_msk():
    naive = dt.datetime(2026, 9, 23, 16, 0)
    utc = local_to_utc(naive)
    assert utc.tzinfo is dt.timezone.utc
    assert utc == dt.datetime(2026, 9, 23, 13, 0, tzinfo=dt.timezone.utc)


def test_local_to_utc_aware_passthrough():
    aware = dt.datetime(2026, 9, 23, 16, 0, tzinfo=dt.timezone.utc)
    assert local_to_utc(aware) == aware


def test_fmt_local_and_none():
    assert fmt_local(dt.datetime(2026, 9, 23, 13, 5)) == "23.09.2026 16:05"
    assert fmt_local(None) == "—"


def test_app_tz_env_override(monkeypatch):
    monkeypatch.setenv("APP_TZ", "Asia/Yekaterinburg")
    assert app_tz().key == "Asia/Yekaterinburg"
    assert to_local(dt.datetime(2026, 9, 23, 13, 0)).hour == 18


def test_app_tz_default_when_empty(monkeypatch):
    monkeypatch.setenv("APP_TZ", "")
    assert app_tz().key == "Europe/Moscow"


def test_app_tz_label():
    assert app_tz_label() == "Europe/Moscow UTC+03:00"


def test_local_utc_offset():
    assert local_utc_offset() == "+03:00"


def test_archive_day_uses_local_date_evening_utc(monkeypatch):
    """23:30 MSK = 20:30 UTC следующего... каталог архива — по MSK-дню."""
    monkeypatch.setenv("APP_TZ", "Europe/Moscow")
    from mnema.worker.tasks import _archive_day
    naive_utc_2030 = dt.datetime(2026, 9, 29, 20, 30)  # = 23:30 MSK 29.09
    assert _archive_day(naive_utc_2030) == "2026-09-29"
    naive_utc_2100 = dt.datetime(2026, 9, 29, 21, 0)   # = 00:00 MSK 30.09
    assert _archive_day(naive_utc_2100) == "2026-09-30"
    assert _archive_day(None) == "unknown"


def test_now_local_input_rounds_up_to_step(monkeypatch):
    from mnema.core import tz
    class FakeDT(dt.datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return cls(2026, 12, 2, 14, 58, 30, tzinfo=tzinfo)
    monkeypatch.setattr(tz.dt, "datetime", FakeDT)
    assert now_local_input() == "2026-12-02T15:00"


def test_now_local_input_exact_step_stays(monkeypatch):
    from mnema.core import tz
    class FakeDT(dt.datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return cls(2026, 12, 2, 14, 55, 0, tzinfo=tzinfo)
    monkeypatch.setattr(tz.dt, "datetime", FakeDT)
    assert now_local_input() == "2026-12-02T14:55"


def test_now_local_input_rolls_to_next_day(monkeypatch):
    from mnema.core import tz
    class FakeDT(dt.datetime):
        @classmethod
        def now(cls, tzinfo=None):
            return cls(2026, 12, 2, 23, 59, 30, tzinfo=tzinfo)
    monkeypatch.setattr(tz.dt, "datetime", FakeDT)
    assert now_local_input() == "2026-12-03T00:00"
