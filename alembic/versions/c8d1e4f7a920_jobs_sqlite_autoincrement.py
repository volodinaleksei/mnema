"""jobs: AUTOINCREMENT на SQLite — id удалённой встречи не переиспользуется

P1-3: без AUTOINCREMENT SQLite выдаёт новой строке освободившийся
максимальный id. Новая встреча получала data/jobs/<id> и проходила проверку
_ensure_full_copy (сравнение только по размеру), подхватывая чужое аудио.
На Postgres id выдаёт последовательность, освобождённые значения не
переиспользуются — миграция там no-op.

Revision ID: c8d1e4f7a920
Revises: 4e2a1c9d7b30
Create Date: 2026-12-09
"""
from __future__ import annotations

from alembic import op

revision = "c8d1e4f7a920"
down_revision = "4e2a1c9d7b30"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        return
    # AUTOINCREMENT в SQLite нельзя включить через ALTER TABLE — только
    # пересозданием таблицы (batch mode) с тем же набором колонок/индексов.
    with op.batch_alter_table(
            "jobs", recreate="always",
            table_kwargs={"sqlite_autoincrement": True}):
        pass


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        return
    with op.batch_alter_table("jobs", recreate="always"):
        pass
