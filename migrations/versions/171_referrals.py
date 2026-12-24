"""Recommend DocuElevate: the code of each person's link, and who came through it."""

import sqlalchemy as sa
from alembic import op

revision = "171_referrals"
down_revision = "169_branding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add both tables. They stay empty until the operator switches the programme on."""
    existing = sa.inspect(op.get_bind()).get_table_names()
    if "referral_codes" not in existing:
        op.create_table(
            "referral_codes",
            sa.Column("owner_id", sa.String(), primary_key=True),
            sa.Column("code", sa.String(16), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if "referrals" not in existing:
        op.create_table(
            "referrals",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("referred_id", sa.String(), nullable=True, unique=True),
            sa.Column("state", sa.String(10), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("rewarded_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_referrals_owner_id", "referrals", ["owner_id"])


def downgrade() -> None:
    """Drop both tables; free months that were given stay."""
    op.drop_table("referrals")
    op.drop_table("referral_codes")
