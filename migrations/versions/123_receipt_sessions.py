"""Monthly receipts session (#1620): state per person and month, and the reminder setting."""

import sqlalchemy as sa
from alembic import op

revision = "123_receipt_sessions"
down_revision = "122_tax_export_format"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create both tables unless they exist."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "receipt_months" not in tables:
        op.create_table(
            "receipt_months",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("month", sa.String(length=7), nullable=False),
            sa.Column("state", sa.String(length=12), nullable=False, server_default="open"),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.UniqueConstraint("owner_id", "month", name="uq_receipt_month"),
        )
        op.create_index("ix_receipt_months_id", "receipt_months", ["id"])
        op.create_index("ix_receipt_months_owner_id", "receipt_months", ["owner_id"])
    if "receipt_reminders" not in tables:
        op.create_table(
            "receipt_reminders",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("weekday", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("week", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("last_sent_month", sa.String(length=7), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        )
        op.create_index("ix_receipt_reminders_id", "receipt_reminders", ["id"])
        op.create_index("ix_receipt_reminders_owner_id", "receipt_reminders", ["owner_id"], unique=True)


def downgrade() -> None:
    """Drop both tables."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    for table in ("receipt_reminders", "receipt_months"):
        if table in tables:
            op.drop_table(table)
