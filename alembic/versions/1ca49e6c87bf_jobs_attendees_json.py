"""jobs_attendees_json

Revision ID: 1ca49e6c87bf
Revises: e7a4c9d2b518
Create Date: 2026-12-19 23:30:38.280498

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '1ca49e6c87bf'
down_revision: Union[str, Sequence[str], None] = 'e7a4c9d2b518'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('attendees_json', sa.JSON(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('jobs', schema=None) as batch_op:
        batch_op.drop_column('attendees_json')
