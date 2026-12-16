"""channel listing

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_listing",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("subject_id", sa.UUID(), sa.ForeignKey("subject.id"), nullable=False),
        sa.Column("channel_key", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("url", sa.String(512)),
        sa.Column("name", sa.String(256)),
        sa.Column("address", sa.String(256)),
        sa.Column("phone", sa.String(64)),
        sa.Column("hours", sa.String(256)),
        sa.Column("rating", sa.String(16)),
        sa.Column("review_count", sa.Integer()),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column(
            "captured_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("subject_id", "channel_key"),
    )
    op.create_index("ix_channel_listing_subject_id", "channel_listing", ["subject_id"])
    op.create_index("ix_channel_listing_channel_key", "channel_listing", ["channel_key"])


def downgrade() -> None:
    op.drop_table("channel_listing")


_ = postgresql
