"""Identifiers learned per Tribe member for routing the Tribe inbox (#1487)."""

import sqlalchemy as sa
from alembic import op

revision = "095_learned_identifiers"
down_revision = "094_tribe_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the table of learned identifier hashes; nothing is learned yet."""
    op.create_table(
        "learned_identifiers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tribe_id", sa.String(64), sa.ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("hint", sa.String(16), nullable=False),
        sa.Column("source_file_id", sa.Integer(), nullable=True),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "tribe_id", "kind", "digest", "user_id", name="uq_learned_identifiers_tribe_kind_digest_user"
        ),
    )
    for column in ("id", "tribe_id", "user_id", "digest"):
        op.create_index(f"ix_learned_identifiers_{column}", "learned_identifiers", [column])


def downgrade() -> None:
    """Drop the learned identifiers."""
    op.drop_table("learned_identifiers")
