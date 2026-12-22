"""Statement checklist (#1630) and bank line imports (#1632)."""

import sqlalchemy as sa
from alembic import op

revision = "141_bank_imports"
down_revision = "143_restore_time_defaults"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("financial_accounts", "statement_url", sa.String(length=500)),
    ("financial_accounts", "statement_hint", sa.String(length=500)),
    ("financial_accounts", "csv_mapping", sa.Text()),
    ("bank_lines", "counterparty_key", sa.String(length=64)),
)
_TABLE = "financial_account_months"


def upgrade() -> None:
    """Add where to fetch a statement, the CSV mapping, the counterparty key and the per-month notes."""
    inspector = sa.inspect(op.get_bind())
    for table, name, kind in _COLUMNS:
        if name not in {column["name"] for column in inspector.get_columns(table)}:
            op.add_column(table, sa.Column(name, kind, nullable=True))
    if "month_by_user" not in {column["name"] for column in inspector.get_columns("financial_account_documents")}:
        op.add_column(
            "financial_account_documents",
            sa.Column("month_by_user", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "account_id",
                sa.Integer(),
                sa.ForeignKey("financial_accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("month", sa.String(length=7), nullable=False),
            sa.Column("not_needed", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("upload_hash", sa.String(length=64), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("account_id", "month", name="uq_financial_account_month"),
        )
        op.create_index("ix_financial_account_months_id", _TABLE, ["id"])
        op.create_index("ix_financial_account_months_owner_id", _TABLE, ["owner_id"])
        op.create_index("ix_financial_account_months_upload_hash", _TABLE, ["upload_hash"])


def downgrade() -> None:
    """Drop the table and the columns."""
    op.drop_table(_TABLE)
    op.drop_column("financial_account_documents", "month_by_user")
    for table, name, _kind in reversed(_COLUMNS):
        op.drop_column(table, name)
