"""Sort an unsorted archive as copies (#1610): runs and their items."""

import sqlalchemy as sa
from alembic import op

revision = "124_archive_sort"
down_revision = "123_receipt_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create both tables unless they exist."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "archive_sort_runs" not in tables:
        op.create_table(
            "archive_sort_runs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("integration_id", sa.Integer(), sa.ForeignKey("user_integrations.id"), nullable=False),
            sa.Column("days", sa.Integer(), nullable=True),
            sa.Column("state", sa.String(length=12), nullable=False, server_default="queued"),
            sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        )
        op.create_index("ix_archive_sort_runs_owner_id", "archive_sort_runs", ["owner_id"])
        op.create_index("ix_archive_sort_runs_integration_id", "archive_sort_runs", ["integration_id"])
    if "archive_sort_items" not in tables:
        op.create_table(
            "archive_sort_items",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "run_id", sa.Integer(), sa.ForeignKey("archive_sort_runs.id", ondelete="CASCADE"), nullable=False
            ),
            sa.Column("file_id", sa.Integer(), nullable=True),
            sa.Column("source_path", sa.Text(), nullable=False),
            sa.Column("target_path", sa.Text(), nullable=False),
            sa.Column("state", sa.String(length=12), nullable=False, server_default="pending"),
            sa.Column("error", sa.String(length=255), nullable=True),
            sa.UniqueConstraint("run_id", "source_path", name="uq_archive_sort_item_source"),
        )
        op.create_index("ix_archive_sort_items_run_id", "archive_sort_items", ["run_id"])
        op.create_index("ix_archive_sort_items_state", "archive_sort_items", ["state"])


def downgrade() -> None:
    """Drop both tables (the copies in Dropbox stay where they are)."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "archive_sort_items" in tables:
        op.drop_table("archive_sort_items")
    if "archive_sort_runs" in tables:
        op.drop_table("archive_sort_runs")
