"""retrieval_check：检索轨道（官方搜索 API 候选池）

Revision ID: 0021
Revises: 0020
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "retrieval_check",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("subject.id"), nullable=False),
        sa.Column("batch", sa.String(40), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("family_id", sa.Uuid(), sa.ForeignKey("query_family.id"), nullable=True),
        sa.Column(
            "prompt_revision_id", sa.Uuid(), sa.ForeignKey("prompt_revision.id"), nullable=True
        ),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("results", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("own", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_retrieval_check_subject_id", "retrieval_check", ["subject_id"])
    op.create_index("ix_retrieval_check_batch", "retrieval_check", ["batch"])


def downgrade() -> None:
    op.drop_table("retrieval_check")
