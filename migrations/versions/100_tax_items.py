"""Tax items (#1529)."""

import sqlalchemy as sa
from alembic import op

revision = "100_tax_items"
down_revision = "099_calendar_feed_tokens"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table of tax relevant documents."""
    if "tax_items" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "tax_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=True),
        sa.Column("tax_year", sa.Integer(), nullable=False),
        sa.Column("person_owner_id", sa.String(), nullable=True),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=True),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column("confidence", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=4), nullable=False, server_default="ai"),
        sa.Column("status", sa.String(length=12), nullable=False, server_default="suggested"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    for column in ("id", "file_id", "owner_id", "tax_year", "person_owner_id", "status"):
        op.create_index(f"ix_tax_items_{column}", "tax_items", [column])


def downgrade() -> None:
    """Drop the table."""
    if "tax_items" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("tax_items")
