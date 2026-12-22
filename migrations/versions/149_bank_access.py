"""PDF statements over FinTS (#1781), an optional kept PIN and Enable Banking (#1633)."""

import sqlalchemy as sa
from alembic import op

revision = "149_bank_access"
down_revision = "142_payment_links"
branch_labels = None
depends_on = None

_COLUMNS = {
    "financial_accounts": (sa.Column("fetch_statements", sa.Boolean(), nullable=False, server_default=sa.false()),),
    "bank_connections": (
        sa.Column("provider", sa.String(length=16), nullable=False, server_default="fints"),
        sa.Column("pin_encrypted", sa.Text(), nullable=True),
        sa.Column("offers_statements", sa.Boolean(), nullable=True),
        sa.Column("consent_until", sa.DateTime(timezone=True), nullable=True),
    ),
}


def upgrade() -> None:
    """Add the new columns, the list of fetched statements and the table for a person's own service key."""
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for table, columns in _COLUMNS.items():
        there = {column["name"] for column in inspector.get_columns(table)}
        for column in columns:
            if column.name not in there:
                op.add_column(table, column.copy())
    if "fetched_statements" not in tables:
        op.create_table(
            "fetched_statements",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "account_id", sa.Integer(), sa.ForeignKey("financial_accounts.id", ondelete="CASCADE"), nullable=False
            ),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("number", sa.String(length=12), nullable=True),
            sa.Column("month", sa.String(length=7), nullable=True),
            sa.Column("sha256", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("account_id", "sha256", name="uq_fetched_statement"),
        )
        for column in ("id", "owner_id", "sha256"):
            op.create_index(f"ix_fetched_statements_{column}", "fetched_statements", [column])
    if "bank_service_keys" not in tables:
        op.create_table(
            "bank_service_keys",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("application_encrypted", sa.Text(), nullable=False),
            sa.Column("private_key_encrypted", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("ix_bank_service_keys_id", "bank_service_keys", ["id"])
        op.create_index("ix_bank_service_keys_owner_id", "bank_service_keys", ["owner_id"], unique=True)


def downgrade() -> None:
    """Drop everything again."""
    op.drop_table("bank_service_keys")
    op.drop_table("fetched_statements")
    for table, columns in _COLUMNS.items():
        for column in columns:
            op.drop_column(table, column.name)
