"""control group for retests and effect records

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "retest",
        sa.Column("control_revision_ids", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    for c in ("control_room", "control_improved", "control_worsened"):
        op.add_column(
            "effect_record", sa.Column(c, sa.Integer(), nullable=False, server_default="0")
        )


def downgrade() -> None:
    for c in ("control_worsened", "control_improved", "control_room"):
        op.drop_column("effect_record", c)
    op.drop_column("retest", "control_revision_ids")
