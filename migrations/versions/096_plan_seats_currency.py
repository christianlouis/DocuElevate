"""Add seats and currency to subscription plans (#1502)."""

import sqlalchemy as sa
from alembic import op

revision = "096_plan_seats_currency"
down_revision = "095_learned_identifiers"
branch_labels = None
depends_on = None


def _columns() -> set[str] | None:
    """Return the plan table's columns, or None when the table does not exist yet (created at app start)."""
    inspector = sa.inspect(op.get_bind())
    if "subscription_plans" not in inspector.get_table_names():
        return None
    return {column["name"] for column in inspector.get_columns("subscription_plans")}


def upgrade() -> None:
    """Plans that exist today were priced per user in USD; new plans default to EUR."""
    columns = _columns()
    if columns is None:
        return
    if "currency" not in columns:
        op.add_column("subscription_plans", sa.Column("currency", sa.String(3), nullable=False, server_default="EUR"))
        op.execute("UPDATE subscription_plans SET currency = 'USD'")
    if "max_seats" not in columns:
        op.add_column("subscription_plans", sa.Column("max_seats", sa.Integer(), nullable=False, server_default="1"))


def downgrade() -> None:
    """Drop the two columns."""
    columns = _columns()
    if columns is None:
        return
    with op.batch_alter_table("subscription_plans") as batch:
        if "max_seats" in columns:
            batch.drop_column("max_seats")
        if "currency" in columns:
            batch.drop_column("currency")
