"""audio_files: UNIQUE(job_id, kind) — гонка check-then-add закрыта на уровне БД

Аудит 12.2026: register_recording_finished проверял существование webm-строки
и вставлял её в той же транзакции (check-then-add). Два параллельных
POST /finished в статусе recording могли оба пройти проверку и создать дубли.
Перед созданием индекса чистим уже существующие дубли (остаётся минимальный id).

Revision ID: d5e9b3a7c014
Revises: c8d1e4f7a920
Create Date: 2026-12-16
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d5e9b3a7c014"
down_revision = "c8d1e4f7a920"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text(
        "DELETE FROM audio_files WHERE id NOT IN "
        "(SELECT MIN(id) FROM audio_files GROUP BY job_id, kind)"))
    if conn.dialect.name == "sqlite":
        with op.batch_alter_table("audio_files", recreate="always") as batch:
            batch.create_unique_constraint("uq_audio_files_job_kind",
                                          ["job_id", "kind"])
    else:
        op.create_unique_constraint("uq_audio_files_job_kind", "audio_files",
                                    ["job_id", "kind"])


def downgrade() -> None:
    op.drop_constraint("uq_audio_files_job_kind", "audio_files",
                       type_="unique")
