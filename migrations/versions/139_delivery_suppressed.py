"""Mark relinked old records that automatic processing must not deliver again (#1780)."""

import sqlalchemy as sa
from alembic import op

revision = "139_delivery_suppressed"
down_revision = "138_bank_connections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add files.delivery_suppressed; every existing document keeps its normal delivery."""
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("files")}
    if "delivery_suppressed" not in columns:
        op.add_column(
            "files", sa.Column("delivery_suppressed", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    """Drop files.delivery_suppressed."""
    op.drop_column("files", "delivery_suppressed")
