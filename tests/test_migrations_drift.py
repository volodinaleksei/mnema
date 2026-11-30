"""Kontrol' drejfa migracij: posle `alembic upgrade head` v sheme dolzhny byt'
vse tablitsy i kolonki ORM. Bez testa takoj drejf tih (ed7180e): api pri zapuske
delaet create_all (novie tablitsy), no kolonki v sushchestvuyushchih tablitsah
nie sozdayutsya — pervoe zhe chtenie padaet 'no such column' na zhivoy BDD."""
from pathlib import Path

from sqlalchemy import create_engine, inspect

REPO = Path(__file__).resolve().parents[1]


def test_migrations_cover_orm_metadata(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from mnema.core.db import Base
    import mnema.core.models  # noqa: F401 — registraciya vseh tablits v metadata

    db = tmp_path / "drift.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "alembic"))
    command.upgrade(cfg, "head")

    insp = inspect(create_engine(f"sqlite:///{db}"))
    db_tables = set(insp.get_table_names())
    missing_tables = set(Base.metadata.tables) - db_tables
    assert not missing_tables, f"нет миграций для таблиц: {missing_tables}"
    for name, table in Base.metadata.tables.items():
        cols = {c["name"] for c in insp.get_columns(name)}
        missing = {c.name for c in table.columns} - cols
        assert not missing, f"{name}: колонки без миграции: {missing}"


def test_migrations_do_not_silence_app_loggers(tmp_path, monkeypatch):
    # in-process `command.upgrade` vyzyvaet fileConfig(alembic.ini), kotoryy po
    # defaultu glushit uzhe sozdannye loggery prilozheniya (mnema.*): ot syrogo
    # caplog-flake do molchaniya v-process utility posle migraciy
    import logging

    from alembic import command
    from alembic.config import Config
    import mnema.core.models  # noqa: F401

    probe = logging.getLogger("mnema.notify_probe")
    db = tmp_path / "logdrift.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "alembic"))
    command.upgrade(cfg, "head")
    assert not probe.disabled