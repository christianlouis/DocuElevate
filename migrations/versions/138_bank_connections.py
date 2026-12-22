"""Bank sign-ins read over FinTS and the lines of an account (#1633)."""

import sqlalchemy as sa
from alembic import op

revision = "138_bank_connections"
down_revision = "137_tribe_member_color"
branch_labels = None
depends_on = None

_FK = "fk_financial_accounts_bank_connection"
_IX = "ix_financial_accounts_bank_connection_id"


def upgrade() -> None:
    """Create bank_connections and bank_lines; link financial_accounts to its connection."""
    inspector = sa.inspect(op.get_bind())
    tables = inspector.get_table_names()
    if "bank_connections" not in tables:
        op.create_table(
            "bank_connections",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("bank_code", sa.String(length=8), nullable=False),
            sa.Column("bank_name", sa.String(length=200), nullable=True),
            sa.Column("server_url", sa.String(length=300), nullable=False),
            sa.Column("login_hash", sa.String(length=64), nullable=False),
            sa.Column("login_encrypted", sa.Text(), nullable=False),
            sa.Column("state_encrypted", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="new"),
            sa.Column("last_error", sa.String(length=40), nullable=True),
            sa.Column("last_fetch_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("busy_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("owner_id", "bank_code", "login_hash", name="uq_bank_connection_login"),
        )
        op.create_index("ix_bank_connections_id", "bank_connections", ["id"])
        op.create_index("ix_bank_connections_owner_id", "bank_connections", ["owner_id"])
    if "bank_lines" not in tables:
        op.create_table(
            "bank_lines",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "account_id",
                sa.Integer(),
                sa.ForeignKey("financial_accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("booking_date", sa.Date(), nullable=False),
            sa.Column("value_date", sa.Date(), nullable=True),
            sa.Column("amount_cents", sa.BigInteger(), nullable=False),
            sa.Column("currency", sa.String(length=3), nullable=False, server_default="EUR"),
            sa.Column("counterparty", sa.String(length=300), nullable=True),
            sa.Column("reference", sa.Text(), nullable=True),
            sa.Column("source", sa.String(length=10), nullable=False, server_default="fints"),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("line_hash", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("account_id", "line_hash", name="uq_bank_line_hash"),
        )
        op.create_index("ix_bank_lines_id", "bank_lines", ["id"])
        op.create_index("ix_bank_lines_owner_id", "bank_lines", ["owner_id"])
        op.create_index("ix_bank_lines_file_id", "bank_lines", ["file_id"])
        op.create_index("ix_bank_lines_account_date", "bank_lines", ["account_id", "booking_date"])
    columns = {column["name"] for column in inspector.get_columns("financial_accounts")}
    if "bank_connection_id" not in columns:
        with op.batch_alter_table("financial_accounts") as batch:
            batch.add_column(sa.Column("bank_connection_id", sa.Integer(), nullable=True))
            batch.add_column(sa.Column("lines_fetched_until", sa.Date(), nullable=True))
            batch.create_foreign_key(_FK, "bank_connections", ["bank_connection_id"], ["id"], ondelete="SET NULL")
            batch.create_index(_IX, ["bank_connection_id"])


def downgrade() -> None:
    """Drop the link and both tables."""
    with op.batch_alter_table("financial_accounts") as batch:
        batch.drop_index(_IX)
        batch.drop_constraint(_FK, type_="foreignkey")
        batch.drop_column("lines_fetched_until")
        batch.drop_column("bank_connection_id")
    op.drop_table("bank_lines")
    op.drop_table("bank_connections")
