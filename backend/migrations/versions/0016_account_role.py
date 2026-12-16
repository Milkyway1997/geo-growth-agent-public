"""channel account role

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "channel_account",
        sa.Column("role", sa.String(10), nullable=False, server_default="secondary"),
    )
    op.add_column(
        "channel_account",
        sa.Column("verified_entity", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("channel_account", "verified_entity")
    op.drop_column("channel_account", "role")
