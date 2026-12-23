"""Daily round for open questions: plan per person (#1587) and when a question comes back (#1635)."""

import sqlalchemy as sa
from alembic import op

revision = "151_notification_plans"
down_revision = "150_answer_links"
branch_labels = None
depends_on = None

_TABLE = "notification_plans"
_ITEMS = "attention_items"


def upgrade() -> None:
    """Create the plan table and add the two columns to the questions."""
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("digest_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("digest_hour", sa.Integer(), nullable=False, server_default="7"),
            sa.Column("quiet_from", sa.Integer(), nullable=True),
            sa.Column("quiet_to", sa.Integer(), nullable=True),
            sa.Column("push_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("seen_language", sa.String(10), nullable=True),
            sa.Column("last_round_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index(f"ix_{_TABLE}_id", _TABLE, ["id"])
        op.create_index(f"ix_{_TABLE}_owner_id", _TABLE, ["owner_id"], unique=True)
    columns = {column["name"] for column in inspector.get_columns(_ITEMS)}
    if "resurface_at" not in columns:
        op.add_column(_ITEMS, sa.Column("resurface_at", sa.DateTime(timezone=True), nullable=True))
    if "resurface_count" not in columns:
        op.add_column(_ITEMS, sa.Column("resurface_count", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    """Drop the plan table and both columns."""
    op.drop_column(_ITEMS, "resurface_count")
    op.drop_column(_ITEMS, "resurface_at")
    op.drop_table(_TABLE)
