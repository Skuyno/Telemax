"""add voice duration to messages

Revision ID: b3d7f1a9c2e4
Revises: f7c2a9e4b1d8
Create Date: 2026-12-06 00:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b3d7f1a9c2e4'
down_revision: Union[str, Sequence[str], None] = 'f7c2a9e4b1d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'messages',
        sa.Column('voice_duration_seconds', sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('messages', 'voice_duration_seconds')
