"""uploads timestamps not null

Revision ID: f1a2b3c4d5e6
Revises: b7c2f4a91d63
Create Date: 2026-11-25
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "f1a2b3c4d5e6"
down_revision = "b7c2f4a91d63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Starye stroki (esli byli) poluchayut tekushchee vremya: model' objavlyaet
    # created_ts/updated_ts non-null, a migraciya sozdavala ih nullable.
    op.execute("UPDATE uploads SET created_ts = CURRENT_TIMESTAMP "
               "WHERE created_ts IS NULL")
    op.execute("UPDATE uploads SET updated_ts = CURRENT_TIMESTAMP "
               "WHERE updated_ts IS NULL")
    with op.batch_alter_table("uploads") as batch:
        batch.alter_column("created_ts", existing_type=sa.DateTime(timezone=True),
                           nullable=False)
        batch.alter_column("updated_ts", existing_type=sa.DateTime(timezone=True),
                           nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("uploads") as batch:
        batch.alter_column("created_ts", existing_type=sa.DateTime(timezone=True),
                           nullable=True)
        batch.alter_column("updated_ts", existing_type=sa.DateTime(timezone=True),
                           nullable=True)
