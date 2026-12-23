"""Packages per Tribe (#1503): the subscription of a Tribe, the active Tribe, and which Tribe a document counts for."""

import sqlalchemy as sa
from alembic import op

revision = "153_tribe_subscriptions"
down_revision = "156_preferred_interface"
branch_labels = None
depends_on = None

_TABLE = "tribe_subscriptions"


def upgrade() -> None:
    """Add the table and the two columns. Nothing is filled in: a Tribe without a row has no package."""
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column(
                "tribe_id", sa.String(length=64), sa.ForeignKey("tribes.id", ondelete="CASCADE"), primary_key=True
            ),
            sa.Column("plan_id", sa.String(length=50), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("billing_cycle", sa.String(length=10), nullable=False, server_default="monthly"),
            sa.Column("period_start", sa.DateTime(timezone=True), nullable=True),
            sa.Column("trial_ends_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("free_of_charge", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("stripe_customer_id", sa.String(length=64), nullable=True),
            sa.Column("stripe_subscription_id", sa.String(length=64), nullable=True),
            sa.Column("contact_id", sa.String(), nullable=True),
            sa.Column("fair_use_noticed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        for column in ("stripe_customer_id", "stripe_subscription_id"):
            op.create_index(f"ix_{_TABLE}_{column}", _TABLE, [column])
    if "active_tribe_id" not in {column["name"] for column in inspector.get_columns("user_profiles")}:
        op.add_column("user_profiles", sa.Column("active_tribe_id", sa.String(length=64), nullable=True))
    if "billing_tribe_id" not in {column["name"] for column in inspector.get_columns("files")}:
        op.add_column("files", sa.Column("billing_tribe_id", sa.String(length=64), nullable=True))
        op.create_index("ix_files_billing_tribe_id", "files", ["billing_tribe_id"])


def downgrade() -> None:
    """Drop everything again."""
    op.drop_index("ix_files_billing_tribe_id", table_name="files")
    op.drop_column("files", "billing_tribe_id")
    op.drop_column("user_profiles", "active_tribe_id")
    op.drop_table(_TABLE)
