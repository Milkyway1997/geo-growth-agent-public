"""Index recent runs, retest dispatch and the daily budget ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Build before dropping the narrower prefix indexes. Use a maintenance
    # window for a large ledger: this migration is atomic and blocks writes.
    for table in ("run", "retest"):
        op.create_index(f"ix_{table}_subject_created", table, ["subject_id", "created_at"])
        op.drop_index(f"ix_{table}_subject_id", table_name=table)
    op.create_index("ix_retest_publication", "retest", ["publication_id"])
    op.create_index("ix_retest_status_due", "retest", ["status", "due_at"])
    op.create_index("ix_model_usage_created", "model_usage", ["created_at"])
    op.create_index(
        "ix_model_usage_context_present",
        "model_usage",
        ["context"],
        postgresql_where=sa.text("context IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_model_usage_context_present", table_name="model_usage")
    op.drop_index("ix_model_usage_created", table_name="model_usage")
    op.drop_index("ix_retest_status_due", table_name="retest")
    op.drop_index("ix_retest_publication", table_name="retest")
    for table in ("run", "retest"):
        op.create_index(f"ix_{table}_subject_id", table, ["subject_id"])
        op.drop_index(f"ix_{table}_subject_created", table_name=table)
