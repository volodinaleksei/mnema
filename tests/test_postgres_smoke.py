"""Smoke-тест Postgres: миграции + Job CRUD + sequence (P2-14).

SQLite не проверяет ``VARCHAR(n)``, не переиспользует id после удаления и не
выполняет часть DDL так же строго, как PostgreSQL. Этот файл прогоняет
реальный Postgres, но только при заданном ``TEST_POSTGRES_URL``; иначе все
тесты пропускаются (штатный полный прогон на SQLite остаётся зелёным).

Изоляция: ``mnema.core.db`` кэширует глобальный engine, а SQLite-тесты держат
общий StaticPool, поэтому все операции с Postgres выполняются в отдельных
подпроцессах (``python -c``). Родительский процесс не трогает DATABASE_URL и
не импортирует ``mnema.core.db``.

Локально (Postgres 16 в докере, драйвер ``psycopg2-binary`` уже в
requirements.txt)::

    docker run --rm -p 5432:5432 -e POSTGRES_PASSWORD=postgres postgres:16
    TEST_POSTGRES_URL=postgresql+psycopg2://postgres:postgres@localhost:5432/mnema_test \
        ./venv/bin/python -m pytest tests/test_postgres_smoke.py -q
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL", "").strip()
RESULT_PREFIX = "RESULT:"


def _driver_name(url: str) -> str:
    """Имя DBAPI-модуля из SQLAlchemy URL (postgresql+psycopg2 -> psycopg2)."""
    scheme = url.split("://", 1)[0]
    if "+" in scheme:
        return scheme.split("+", 1)[1]
    # SQLAlchemy для "postgresql://" по умолчанию берёт psycopg2.
    return "psycopg2"


pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="TEST_POSTGRES_URL не задан (пример: "
           "postgresql+psycopg2://postgres:postgres@localhost:5432/mnema_test)",
)

if POSTGRES_URL:
    # Драйвер импортируем лениво: без TEST_POSTGRES_URL модуль не должен
    # требовать psycopg2, а при заданном URL даём понятный skip вместо
    # ImportError/ModuleNotFoundError из SQLAlchemy.
    pytest.importorskip(
        _driver_name(POSTGRES_URL),
        reason=f"нет драйвера {_driver_name(POSTGRES_URL)!r} для {POSTGRES_URL}",
    )


def _subprocess_env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = POSTGRES_URL
    env["DATA_DIR"] = str(tmp_path / "data")
    env["ARCHIVE_DIR"] = str(tmp_path / "archive")
    # В постановке в очередь этот файл не участвует, но пусть redis будет
    # заведомо мёртвым, как и в остальных тестах.
    env["REDIS_URL"] = "redis://127.0.0.1:6399/0"
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(REPO), env.get("PYTHONPATH", "")) if p
    )
    return env


@pytest.fixture(scope="module")
def postgres_schema(tmp_path_factory):
    """`alembic upgrade head` на TEST_POSTGRES_URL (отдельным процессом)."""
    tmp_path = tmp_path_factory.mktemp("postgres-migrate")
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO,
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, (
        "alembic upgrade head на Postgres упал:\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return POSTGRES_URL


def _run_pg_script(script: str, tmp_path: Path) -> dict:
    """Выполнить сценарий в чистом процессе и вернуть его RESULT-payload."""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, (
        "сценарий на Postgres упал:\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    results = [line[len(RESULT_PREFIX):] for line in proc.stdout.splitlines()
               if line.startswith(RESULT_PREFIX)]
    assert results, f"сценарий не вернул {RESULT_PREFIX}<json>:\n{proc.stdout}"
    return json.loads(results[-1])


# Общие импорты сценария: приложение читает DATABASE_URL из окружения
# подпроцесса, поэтому engine создаётся уже на Postgres.
_PREAMBLE = """
import json

from mnema.core.db import get_session
from mnema.core.jobs_api import create_job, delete_job
from mnema.core.models import Job

LINK = "https://zoom.us/j/12345678901"


def emit(**payload):
    print("RESULT:" + json.dumps(payload))
"""


def test_job_roundtrip_with_512_char_topic(postgres_schema, tmp_path):
    """Job/topic длиной 512 создаётся, читается и удаляется на Postgres."""
    script = _PREAMBLE + """
TOPIC = "topic-" + "x" * 506  # ровно 512: предел VARCHAR(512)
job = create_job(meeting_link=LINK, topic=TOPIC)
job_id = job.id
with get_session() as s:
    row = s.get(Job, job_id)
    stored_topic = row.topic
    stored_meeting_id = row.zoom_meeting_id
deleted = delete_job(job_id)
with get_session() as s:
    gone = s.get(Job, job_id) is None
emit(id=job_id, topic=stored_topic, meeting_id=stored_meeting_id,
     deleted=deleted, gone=gone)
"""
    result = _run_pg_script(script, tmp_path)

    assert result["topic"] == "topic-" + "x" * 506
    assert len(result["topic"]) == 512
    assert result["meeting_id"] == "12345678901"
    assert result["deleted"] is True
    assert result["gone"] is True


def test_job_id_is_not_reused_after_delete(postgres_schema, tmp_path):
    """Postgres sequence не отдаёт id удалённого job повторно (P1-3)."""
    script = _PREAMBLE + """
first = create_job(meeting_link=LINK, topic="first")
first_id = first.id
deleted = delete_job(first_id)
second = create_job(meeting_link=LINK, topic="second")
second_id = second.id
delete_job(second_id)
emit(first_id=first_id, second_id=second_id, deleted=deleted)
"""
    result = _run_pg_script(script, tmp_path)

    assert result["deleted"] is True
    assert result["second_id"] != result["first_id"]
    assert result["second_id"] > result["first_id"]


def test_topic_longer_than_column_is_clipped(postgres_schema, tmp_path):
    """513 символов обрезаются до VARCHAR(512) до записи (P2-1), без DataError."""
    script = _PREAMBLE + """
job = create_job(meeting_link=LINK, topic="y" * 513)
job_id = job.id
with get_session() as s:
    stored_len = len(s.get(Job, job_id).topic)
deleted = delete_job(job_id)
emit(id=job_id, stored_len=stored_len, deleted=deleted)
"""
    result = _run_pg_script(script, tmp_path)

    assert result["stored_len"] == 512
    assert result["deleted"] is True
