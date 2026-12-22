"""Payments and the receipts that belong to them (#1606)."""

import sqlalchemy as sa
from alembic import op

revision = "142_payment_links"
down_revision = "141_bank_imports"
branch_labels = None
depends_on = None

_TABLE = "payment_links"
_INDEXED = ("id", "owner_id", "line_id", "file_id")


def upgrade() -> None:
    """Add the links between bank lines and receipts and the mark for payments without a receipt."""
    inspector = sa.inspect(op.get_bind())
    if "no_receipt_needed" not in {column["name"] for column in inspector.get_columns("bank_lines")}:
        op.add_column(
            "bank_lines",
            sa.Column("no_receipt_needed", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("line_id", sa.Integer(), sa.ForeignKey("bank_lines.id", ondelete="CASCADE"), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("status", sa.String(length=10), nullable=False),
            sa.Column("rule", sa.String(length=10), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("line_id", "file_id", name="uq_payment_link"),
        )
        for column in _INDEXED:
            op.create_index(f"ix_payment_links_{column}", _TABLE, [column])


def downgrade() -> None:
    """Drop the links and the mark."""
    op.drop_table(_TABLE)
    op.drop_column("bank_lines", "no_receipt_needed")
