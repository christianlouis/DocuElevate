"""Add seats and currency to subscription plans (#1502)."""

import sqlalchemy as sa
from alembic import op

revision = "092_plan_seats_currency"
down_revision = "091_pdf_password_preference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Plans that exist today were priced per user in USD; new plans default to EUR."""
    op.add_column("subscription_plans", sa.Column("currency", sa.String(3), nullable=False, server_default="EUR"))
    op.add_column("subscription_plans", sa.Column("max_seats", sa.Integer(), nullable=False, server_default="1"))
    op.execute("UPDATE subscription_plans SET currency = 'USD'")


def downgrade() -> None:
    """Drop the two columns."""
    with op.batch_alter_table("subscription_plans") as batch:
        batch.drop_column("max_seats")
        batch.drop_column("currency")
