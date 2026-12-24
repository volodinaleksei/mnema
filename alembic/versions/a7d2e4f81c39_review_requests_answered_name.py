"""review_requests: answered_name (имя ответа оператора переживает rerun)

Revision ID: a7d2e4f81c39
Revises: 1ca49e6c87bf
Create Date: 2026-12-24 21:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7d2e4f81c39'
down_revision: Union[str, Sequence[str], None] = '1ca49e6c87bf'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('review_requests', schema=None) as batch_op:
        batch_op.add_column(sa.Column('answered_name', sa.String(length=255),
                                      nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('review_requests', schema=None) as batch_op:
        batch_op.drop_column('answered_name')
