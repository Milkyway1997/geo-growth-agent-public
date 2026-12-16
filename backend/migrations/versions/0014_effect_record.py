"""effect record

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "effect_record",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("retest_id", sa.UUID(), sa.ForeignKey("retest.id"), nullable=False),
        sa.Column("subject_id", sa.UUID(), sa.ForeignKey("subject.id"), nullable=False),
        sa.Column("business_type", sa.String(24), nullable=False),
        sa.Column("action_kind", sa.String(32), nullable=False),
        sa.Column("cluster", sa.String(200), nullable=False),
        sa.Column("channel", sa.String(64)),
        sa.Column("paired_known", sa.Integer(), nullable=False),
        sa.Column("room_to_improve", sa.Integer(), nullable=False),
        sa.Column("improved", sa.Integer(), nullable=False),
        sa.Column("worsened", sa.Integer(), nullable=False),
        sa.Column("unknown_pairs", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("retest_id"),
    )
    op.create_index("ix_effect_record_subject_id", "effect_record", ["subject_id"])
    op.create_index("ix_effect_record_business_type", "effect_record", ["business_type"])
    op.create_index("ix_effect_record_action_kind", "effect_record", ["action_kind"])


def downgrade() -> None:
    op.drop_table("effect_record")
