"""media assets for illustrated content

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "media_asset",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "subject_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("subject.id"), nullable=False
        ),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_url", sa.String(1024)),
        sa.Column("page_url", sa.String(1024)),
        sa.Column("file_path", sa.String(512), nullable=False),
        sa.Column("content_type", sa.String(48), nullable=False),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("width", sa.Integer()),
        sa.Column("height", sa.Integer()),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("caption", sa.String(300), nullable=False, server_default=""),
        sa.Column("use", sa.String(40)),
        sa.Column("status", sa.String(12), nullable=False, server_default="active"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("subject_id", "sha256", name="uq_media_subject_sha"),
    )
    op.create_index("ix_media_asset_subject_id", "media_asset", ["subject_id"])


def downgrade() -> None:
    op.drop_index("ix_media_asset_subject_id", "media_asset")
    op.drop_table("media_asset")
