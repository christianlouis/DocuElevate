"""Links that answer one question without signing in (#1586)."""

import sqlalchemy as sa
from alembic import op

revision = "150_answer_links"
down_revision = "156_preferred_interface"
branch_labels = None
depends_on = None

_TABLE = "attention_answer_links"


def upgrade() -> None:
    """Create the table with the hashed secrets."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("attention_items.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    for column in ("id", "item_id", "owner_id"):
        op.create_index(f"ix_{_TABLE}_{column}", _TABLE, [column])


def downgrade() -> None:
    """Drop the table."""
    op.drop_table(_TABLE)
