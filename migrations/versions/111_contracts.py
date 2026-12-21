"""Contracts and fixed costs (#1531): contracts, their documents and earlier prices."""

import sqlalchemy as sa
from alembic import op

revision = "111_contracts"
down_revision = "110_fact_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the three tables when they do not exist yet."""
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "contracts" not in tables:
        op.create_table(
            "contracts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(length=255), nullable=True),
            sa.Column("provider", sa.String(length=200), nullable=False),
            sa.Column("provider_key", sa.String(length=200), nullable=False),
            sa.Column("kind", sa.String(length=40), nullable=True),
            sa.Column("reference", sa.String(length=200), nullable=True),
            sa.Column("reference_key", sa.String(length=200), nullable=True),
            sa.Column("price_cents", sa.Integer(), nullable=True),
            sa.Column("currency", sa.String(length=3), nullable=True),
            sa.Column("period", sa.String(length=12), nullable=True),
            sa.Column("start_date", sa.Date(), nullable=True),
            sa.Column("renews_on", sa.Date(), nullable=True),
            sa.Column("cancel_by", sa.Date(), nullable=True),
            sa.Column("status", sa.String(length=12), nullable=False, server_default="suggested"),
            sa.Column("source", sa.String(length=4), nullable=False, server_default="ai"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        for name in ("id", "owner_id", "provider_key", "reference_key", "status"):
            op.create_index(f"ix_contracts_{name}", "contracts", [name])
    if "contract_documents" not in tables:
        op.create_table(
            "contract_documents",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("contract_id", "file_id", name="uq_contract_documents_contract_file"),
        )
        for name in ("id", "contract_id", "file_id"):
            op.create_index(f"ix_contract_documents_{name}", "contract_documents", [name])
    if "contract_prices" not in tables:
        op.create_table(
            "contract_prices",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id", ondelete="CASCADE"), nullable=False),
            sa.Column("price_cents", sa.Integer(), nullable=False),
            sa.Column("currency", sa.String(length=3), nullable=True),
            sa.Column("period", sa.String(length=12), nullable=True),
            sa.Column("valid_until", sa.Date(), nullable=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        for name in ("id", "contract_id"):
            op.create_index(f"ix_contract_prices_{name}", "contract_prices", [name])


def downgrade() -> None:
    """Drop the three tables."""
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "contract_prices" in tables:
        for name in ("contract_id", "id"):
            op.drop_index(f"ix_contract_prices_{name}", table_name="contract_prices")
        op.drop_table("contract_prices")
    if "contract_documents" in tables:
        for name in ("file_id", "contract_id", "id"):
            op.drop_index(f"ix_contract_documents_{name}", table_name="contract_documents")
        op.drop_table("contract_documents")
    if "contracts" in tables:
        for name in ("status", "reference_key", "provider_key", "owner_id", "id"):
            op.drop_index(f"ix_contracts_{name}", table_name="contracts")
        op.drop_table("contracts")
