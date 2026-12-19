"""Tax folder exports (#1530)."""

import sqlalchemy as sa
from alembic import op

revision = "101_tax_exports"
down_revision = "100_tax_items"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table of generated tax folder ZIP files."""
    if "tax_exports" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "tax_exports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("tax_year", sa.Integer(), nullable=False),
        sa.Column("person_owner_id", sa.String(), nullable=True),
        sa.Column("include_unchecked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(length=10), nullable=False, server_default="pending"),
        sa.Column("file_path", sa.String(), nullable=True),
        sa.Column("item_count", sa.Integer(), nullable=True),
        sa.Column("share_token_hash", sa.String(length=64), nullable=True),
        sa.Column("share_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_tax_exports_id", "tax_exports", ["id"])
    op.create_index("ix_tax_exports_owner_id", "tax_exports", ["owner_id"])
    op.create_index("ix_tax_exports_share_token_hash", "tax_exports", ["share_token_hash"], unique=True)


def downgrade() -> None:
    """Drop the table."""
    if "tax_exports" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("tax_exports")
