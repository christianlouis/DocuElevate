"""Drafts of own letters, and the addresses a person wrote down for them (#1943)."""

import sqlalchemy as sa
from alembic import op

revision = "178_letter_drafts"
down_revision = "176_earlier_corrections"
branch_labels = None
depends_on = None

_DRAFTS = "letter_drafts"
_ADDRESSES = "letter_addresses"


def upgrade() -> None:
    """Add both tables."""
    existing = sa.inspect(op.get_bind()).get_table_names()
    now = sa.func.now()
    if _DRAFTS not in existing:
        op.create_table(
            _DRAFTS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("kind", sa.String(12), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id", ondelete="SET NULL"), nullable=True),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("filed_file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("filed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        )
        for column in ("id", "owner_id", "file_id", "contract_id", "filed_file_id"):
            op.create_index(f"ix_{_DRAFTS}_{column}", _DRAFTS, [column])
    if _ADDRESSES not in existing:
        op.create_table(
            _ADDRESSES,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("party_key", sa.String(200), server_default="", nullable=False),
            sa.Column("name", sa.String(80), server_default="", nullable=False),
            sa.Column("extra", sa.String(80), server_default="", nullable=False),
            sa.Column("street", sa.String(80), server_default="", nullable=False),
            sa.Column("zip", sa.String(12), server_default="", nullable=False),
            sa.Column("city", sa.String(80), server_default="", nullable=False),
            sa.Column("country", sa.String(80), server_default="", nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
            sa.UniqueConstraint("owner_id", "party_key", name="uq_letter_addresses_owner_party"),
        )
        for column in ("id", "owner_id"):
            op.create_index(f"ix_{_ADDRESSES}_{column}", _ADDRESSES, [column])


def downgrade() -> None:
    """Drop both tables."""
    op.drop_table(_ADDRESSES)
    op.drop_table(_DRAFTS)
