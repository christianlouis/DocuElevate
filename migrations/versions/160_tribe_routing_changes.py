"""History of the rules that decide who gets a Tribe's shared post (#1146)."""

import sqlalchemy as sa
from alembic import op

revision = "160_tribe_routing_changes"
down_revision = "161_statement_ai_read"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the table. Changes made before this migration have no entry."""
    if "tribe_routing_changes" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "tribe_routing_changes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tribe_id", sa.String(64), sa.ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("target_id", sa.String(64), nullable=True),
        sa.Column("user_id", sa.String(), nullable=True),
        sa.Column("actor_id", sa.String(), nullable=True),
        sa.Column("before", sa.Text(), nullable=True),
        sa.Column("after", sa.Text(), nullable=True),
        sa.Column("undoes", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("undoes", name="uq_tribe_routing_changes_undoes"),
    )
    for column in ("id", "tribe_id", "user_id", "actor_id"):
        op.create_index(f"ix_tribe_routing_changes_{column}", "tribe_routing_changes", [column])


def downgrade() -> None:
    """Drop the history. The rules themselves stay as they are."""
    op.drop_table("tribe_routing_changes")
