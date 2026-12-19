"""Calendar feed tokens (#1526)."""

import sqlalchemy as sa
from alembic import op

revision = "099_calendar_feed_tokens"
down_revision = "098_fact_reminders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table that holds the hashed subscription secrets."""
    if "calendar_feed_tokens" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "calendar_feed_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_calendar_feed_tokens_id", "calendar_feed_tokens", ["id"])
    op.create_index("ix_calendar_feed_tokens_owner_id", "calendar_feed_tokens", ["owner_id"], unique=True)
    op.create_index("ix_calendar_feed_tokens_token_hash", "calendar_feed_tokens", ["token_hash"], unique=True)


def downgrade() -> None:
    """Drop the table; every subscription URL stops working."""
    if "calendar_feed_tokens" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("calendar_feed_tokens")
