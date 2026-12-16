"""channel account

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_account",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("subject_id", sa.UUID(), sa.ForeignKey("subject.id"), nullable=False),
        sa.Column("channel_key", sa.String(32), nullable=False),
        sa.Column("handle", sa.String(128), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("weekly_cap", sa.Integer(), nullable=False),
        sa.Column("declaration_status", sa.String(16), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("subject_id", "channel_key", "handle"),
    )
    op.create_index("ix_channel_account_subject_id", "channel_account", ["subject_id"])


def downgrade() -> None:
    op.drop_table("channel_account")
