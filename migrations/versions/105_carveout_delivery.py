"""Carve-out decisions and copy deliveries (#1145)."""

import sqlalchemy as sa
from alembic import op

revision = "105_carveout_delivery"
down_revision = "104_page_completeness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Store the admin's decision per document and one row per delivered copy."""
    inspector = sa.inspect(op.get_bind())
    if "recipient_classifications" in inspector.get_table_names():
        columns = {c["name"] for c in inspector.get_columns("recipient_classifications")}
        if "confirmed_recipients" not in columns:
            op.add_column("recipient_classifications", sa.Column("confirmed_recipients", sa.Text(), nullable=True))
            op.add_column("recipient_classifications", sa.Column("confirmed_by", sa.String(), nullable=True))
            op.add_column(
                "recipient_classifications", sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True)
            )
    if "carveout_deliveries" not in inspector.get_table_names():
        op.create_table(
            "carveout_deliveries",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("tribe_id", sa.String(64), nullable=False),
            sa.Column("run_by", sa.String(), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("destination_id", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("file_id", "user_id", "destination_id", name="uq_carveout_deliveries_file_user_dest"),
        )
        for column in ("id", "tribe_id", "run_by", "file_id", "user_id"):
            op.create_index(f"ix_carveout_deliveries_{column}", "carveout_deliveries", [column])


def downgrade() -> None:
    """Drop the table and the decision columns."""
    op.drop_table("carveout_deliveries")
    with op.batch_alter_table("recipient_classifications") as batch:
        batch.drop_column("confirmed_at")
        batch.drop_column("confirmed_by")
        batch.drop_column("confirmed_recipients")
