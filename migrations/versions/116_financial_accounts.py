"""Financial accounts learned from filed statements (#1629)."""

import sqlalchemy as sa
from alembic import op

revision = "116_financial_accounts"
down_revision = "114_filing_structure"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the account and link tables when they do not exist yet."""
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "financial_accounts" not in tables:
        op.create_table(
            "financial_accounts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("institution", sa.String(length=200), nullable=True),
            sa.Column("kind", sa.String(length=20), nullable=False, server_default="current"),
            sa.Column("label", sa.String(length=200), nullable=True),
            sa.Column("number_encrypted", sa.Text(), nullable=True),
            sa.Column("number_hash", sa.String(length=64), nullable=True),
            sa.Column("number_last4", sa.String(length=8), nullable=True),
            sa.Column("rhythm", sa.String(length=10), nullable=False, server_default="monthly"),
            sa.Column("purpose", sa.String(length=10), nullable=False, server_default="private"),
            sa.Column("property_name", sa.String(length=120), nullable=True),
            sa.Column("status", sa.String(length=10), nullable=False, server_default="suggested"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("ix_financial_accounts_id", "financial_accounts", ["id"])
        op.create_index("ix_financial_accounts_owner_id", "financial_accounts", ["owner_id"])
        op.create_index("ix_financial_accounts_number_hash", "financial_accounts", ["number_hash"])
        op.create_index("ix_financial_accounts_status", "financial_accounts", ["status"])
    if "financial_account_documents" not in tables:
        op.create_table(
            "financial_account_documents",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "account_id",
                sa.Integer(),
                sa.ForeignKey("financial_accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("statement_month", sa.String(length=7), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("file_id", name="uq_financial_account_documents_file_id"),
        )
        op.create_index("ix_financial_account_documents_id", "financial_account_documents", ["id"])
        op.create_index("ix_financial_account_documents_account_id", "financial_account_documents", ["account_id"])
        op.create_index("ix_financial_account_documents_owner_id", "financial_account_documents", ["owner_id"])


def downgrade() -> None:
    """Drop both tables."""
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "financial_account_documents" in tables:
        op.drop_table("financial_account_documents")
    if "financial_accounts" in tables:
        op.drop_table("financial_accounts")
