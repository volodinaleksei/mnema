"""SQLite должен проверять FOREIGN KEY так же, как Postgres."""
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError


def test_sqlite_foreign_keys_are_enabled(tmp_path):
    from mnema.core.db import Base, _init_sqlite_pragmas
    import mnema.core.models  # noqa: F401
    engine = create_engine(f"sqlite:///{tmp_path}/db.sqlite")
    _init_sqlite_pragmas(engine)
    Base.metadata.create_all(engine)
    with engine.connect() as c:
        assert c.execute(text("PRAGMA foreign_keys")).scalar() == 1
        with pytest.raises(IntegrityError):
            c.execute(text(
                "INSERT INTO protocols (job_id, created_ts) "
                "VALUES (999999, '2026-01-01 00:00:00')"))
