"""One question model for every "Needs you" item (#1585): table attention_items."""

import sqlalchemy as sa
from alembic import op

revision = "121_attention_items"
down_revision = "119_api_token_scopes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create attention_items (skipped when it exists already)."""
    inspector = sa.inspect(op.get_bind())
    if "attention_items" in inspector.get_table_names():
        return
    op.create_table(
        "attention_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("owner_id", sa.String(255), nullable=True),
        sa.Column("tribe_id", sa.String(64), nullable=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=True),
        sa.Column("question", sa.String(300), nullable=False),
        sa.Column("options", sa.Text(), nullable=False),
        sa.Column("answerable_by", sa.Text(), nullable=False, server_default='"owner"'),
        sa.Column("agent_may_answer", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("context", sa.Text(), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("snooze_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("state", sa.String(12), nullable=False, server_default="open"),
        sa.Column("answer_key", sa.String(100), nullable=True),
        sa.Column("answered_by", sa.String(255), nullable=True),
        sa.Column("answered_via", sa.String(10), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_attention_items_id", "attention_items", ["id"])
    op.create_index("ix_attention_items_kind", "attention_items", ["kind"])
    op.create_index("ix_attention_items_tribe_id", "attention_items", ["tribe_id"])
    op.create_index("ix_attention_items_file_id", "attention_items", ["file_id"])
    op.create_index("ix_attention_items_owner_state", "attention_items", ["owner_id", "state"])


def downgrade() -> None:
    """Drop the table."""
    op.drop_table("attention_items")
