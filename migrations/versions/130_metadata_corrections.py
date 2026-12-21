"""Remember metadata corrections to learn from them (#1709)."""

import sqlalchemy as sa
from alembic import op

revision = "130_metadata_corrections"
down_revision = "129_paperless_import"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create metadata_corrections."""
    if "metadata_corrections" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "metadata_corrections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("field", sa.String(length=40), nullable=False),
        sa.Column("ai_value", sa.Text(), nullable=True),
        sa.Column("user_value", sa.Text(), nullable=True),
        sa.Column("correspondent", sa.String(length=300), nullable=True),
        sa.Column("correspondent_key", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_metadata_corrections_owner_id", "metadata_corrections", ["owner_id"])
    op.create_index("ix_metadata_corrections_file_id", "metadata_corrections", ["file_id"])
    op.create_index("ix_metadata_corrections_correspondent_key", "metadata_corrections", ["correspondent_key"])
    op.create_index("ix_metadata_corrections_created_at", "metadata_corrections", ["created_at"])


def downgrade() -> None:
    """Drop metadata_corrections; the corrections on the documents themselves stay."""
    for name in ("created_at", "correspondent_key", "file_id", "owner_id"):
        op.drop_index(f"ix_metadata_corrections_{name}", table_name="metadata_corrections")
    op.drop_table("metadata_corrections")
