"""Смена DATABASE_URL на Postgres не должна упираться в отсутствие драйвера."""
from pathlib import Path

import pytest


def test_requirements_include_postgres_driver():
    text = (Path(__file__).resolve().parent.parent
            / "requirements.txt").read_text(encoding="utf-8")
    assert "psycopg" in text


def test_postgres_dialect_can_be_created_without_connecting():
    pytest.importorskip("psycopg2")
    from sqlalchemy import create_engine
    engine = create_engine("postgresql://user:pass@localhost/db")
    assert engine.dialect.name == "postgresql"
