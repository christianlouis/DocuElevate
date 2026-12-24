"""Log of the calls a webhook destination made (#1558)."""

import sqlalchemy as sa
from alembic import op

revision = "167_outgoing_webhook_calls"
down_revision = "160_tribe_routing_changes"
branch_labels = None
depends_on = None

_TABLE = "outgoing_webhook_calls"


def upgrade() -> None:
    """Add the table."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "integration_id", sa.Integer(), sa.ForeignKey("user_integrations.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=True),
        sa.Column("delivery_id", sa.String(36), nullable=False),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default="1", nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(300), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("is_test", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    for column in ("id", "integration_id", "owner_id", "file_id", "created_at"):
        op.create_index(f"ix_{_TABLE}_{column}", _TABLE, [column])


def downgrade() -> None:
    """Drop the log."""
    op.drop_table(_TABLE)
