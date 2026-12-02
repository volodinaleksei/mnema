"""awaiting_review без deadline не должен висеть вечно."""
import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    return engine


def test_awaiting_review_without_deadline_expires(db, monkeypatch):
    monkeypatch.setenv("REVIEW_TIMEOUT_HOURS", "48")
    from mnema.core.db import get_session
    from mnema.core.models import Job, ReviewRequest
    from mnema.core.pipeline import review_timeout_check

    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=49)
    with get_session() as s:
        job = Job(topic="Old", status="awaiting_review", created_ts=old)
        s.add(job)
        s.flush()
        s.add(ReviewRequest(job_id=job.id, cluster_label="SPEAKER_00"))
        jid = job.id
        s.commit()

    assert review_timeout_check() == 1
    with get_session() as s:
        assert s.get(Job, jid).status == "processing"
        rr = s.query(ReviewRequest).filter_by(job_id=jid).one()
        assert rr.status == "timeout"
