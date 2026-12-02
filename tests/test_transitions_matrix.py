"""Полная матрица ALLOWED_TRANSITIONS (аудит 12.2026).

Раньше контракт state-machine (самый рискованный в проекте — по нему крутится
весь web-bot) проверялся тремя ассертами «"uploading" in dict». Здесь каждый
разрешённый переход прогоняется через transition(), а каждый недопустимый —
проверяется на ValueError без изменения статуса.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-trans.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

from mnema.core.models import JOB_STATUSES  # noqa: E402
from mnema.core.pipeline import ALLOWED_TRANSITIONS, transition  # noqa: E402

STATUSES = sorted(set(JOB_STATUSES)
                  | {t for targets in ALLOWED_TRANSITIONS.values() for t in targets})

ALLOWED_PAIRS = [(cur, new) for cur, targets in sorted(ALLOWED_TRANSITIONS.items())
                 for new in sorted(targets)]
DISALLOWED_PAIRS = [(cur, new) for cur in STATUSES for new in STATUSES
                    if cur != new and new not in ALLOWED_TRANSITIONS.get(cur, set())]


@pytest.fixture(scope="module")
def matrix_engine():
    """Схема строится один раз на модуль; привязка глобального движка —
    на каждый тест (conftest-автофикстура сбрасывает его после теста)."""
    from mnema.core.db import Base
    import mnema.core.models  # регистрация таблиц
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    yield engine
    from mnema.core.db import set_engine_for_test
    set_engine_for_test(None)


@pytest.fixture(autouse=True)
def _bind_engine(matrix_engine):
    from mnema.core.db import set_engine_for_test
    set_engine_for_test(matrix_engine)
    yield


def _mk_job(status: str) -> int:
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic="T", status=status,
                start_at=dt.datetime.now(dt.timezone.utc))
        s.add(j)
        s.commit()
        return j.id


def test_matrix_covers_all_known_statuses():
    # models.JOB_STATUSES — SSOT: состав матрицы и константы совпадают
    from mnema.core.models import JOB_STATUSES
    assert set(ALLOWED_TRANSITIONS) == set(JOB_STATUSES)
    for s in STATUSES:
        assert s in ALLOWED_TRANSITIONS, s
        assert s in JOB_STATUSES, s
    # нет пустых значений вне известных статусов
    for cur, targets in ALLOWED_TRANSITIONS.items():
        for t in targets:
            assert t != cur  # self-переход обрабатывается как TransitionRace, не как цель


@pytest.mark.parametrize(("cur", "new"), ALLOWED_PAIRS)
def test_allowed_transition_is_applied(cur, new):
    jid = _mk_job(cur)
    job = transition(jid, new, notify=False)
    assert job.status == new


@pytest.mark.parametrize(("cur", "new"), DISALLOWED_PAIRS)
def test_disallowed_transition_raises_and_keeps_status(cur, new):
    jid = _mk_job(cur)
    with pytest.raises(ValueError):
        transition(jid, new, notify=False)
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        assert s.get(Job, jid).status == cur


@pytest.mark.parametrize("status", STATUSES)
def test_same_status_is_race_not_value_error(status):
    # cur == new: штатное "уже там" (TransitionRace), а не ValueError
    jid = _mk_job(status)
    with pytest.raises(Exception) as ei:
        transition(jid, status, notify=False)
    assert not isinstance(ei.value, ValueError)
