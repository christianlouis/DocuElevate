"""Throwaway accounts of a public demo instance (#1534)."""

import sqlalchemy as sa
from alembic import op

revision = "102_demo_accounts"
down_revision = "101_tax_exports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table of demo accounts."""
    if "demo_accounts" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "demo_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("client_hash", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_demo_accounts_id", "demo_accounts", ["id"])
    op.create_index("ix_demo_accounts_owner_id", "demo_accounts", ["owner_id"], unique=True)
    op.create_index("ix_demo_accounts_client_hash", "demo_accounts", ["client_hash"])
    op.create_index("ix_demo_accounts_expires_at", "demo_accounts", ["expires_at"])


def downgrade() -> None:
    """Drop the table."""
    if "demo_accounts" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("demo_accounts")
