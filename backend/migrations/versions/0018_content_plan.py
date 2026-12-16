"""content plan; effect horizon

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_plan",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "subject_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("subject.id"), nullable=False
        ),
        sa.Column("week", sa.String(10), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="active"),
        sa.Column("version", sa.String(24), nullable=False),
        sa.Column("seed", sa.String(80), nullable=False),
        sa.Column("items", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("controls", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("basis", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_content_plan_subject_id", "content_plan", ["subject_id"])
    op.add_column(
        "effect_record", sa.Column("horizon_days", sa.Integer(), nullable=False, server_default="7")
    )


def downgrade() -> None:
    op.drop_column("effect_record", "horizon_days")
    op.drop_index("ix_content_plan_subject_id", "content_plan")
    op.drop_table("content_plan")
