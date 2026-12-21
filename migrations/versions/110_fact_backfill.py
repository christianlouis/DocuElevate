"""Facts backfill for older documents (#1528): job table and a per-file check mark."""

import sqlalchemy as sa
from alembic import op

revision = "110_fact_backfill"
down_revision = "109_document_merge_proposals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the job table and add ``files.facts_checked_at`` when they do not exist yet."""
    inspector = sa.inspect(op.get_bind())
    if "facts_checked_at" not in {c["name"] for c in inspector.get_columns("files")}:
        with op.batch_alter_table("files") as batch:
            batch.add_column(sa.Column("facts_checked_at", sa.DateTime(timezone=True), nullable=True))
    if "fact_backfill_jobs" not in inspector.get_table_names():
        op.create_table(
            "fact_backfill_jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(length=255), nullable=True),
            sa.Column("since", sa.Date(), nullable=False),
            sa.Column("max_file_id", sa.Integer(), nullable=False),
            sa.Column("last_file_id", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=12), nullable=False, server_default="running"),
            sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("processed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("facts_found", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_fact_backfill_jobs_id", "fact_backfill_jobs", ["id"])
        op.create_index("ix_fact_backfill_jobs_owner_id", "fact_backfill_jobs", ["owner_id"])
        op.create_index("ix_fact_backfill_jobs_status", "fact_backfill_jobs", ["status"])


def downgrade() -> None:
    """Drop the job table and the column."""
    inspector = sa.inspect(op.get_bind())
    if "fact_backfill_jobs" in inspector.get_table_names():
        for name in ("status", "owner_id", "id"):
            op.drop_index(f"ix_fact_backfill_jobs_{name}", table_name="fact_backfill_jobs")
        op.drop_table("fact_backfill_jobs")
    if "facts_checked_at" in {c["name"] for c in inspector.get_columns("files")}:
        with op.batch_alter_table("files") as batch:
            batch.drop_column("facts_checked_at")
