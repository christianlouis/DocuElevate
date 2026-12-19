"""Tribe inbox for Tribe sources without a fixed user, sheets for several people (#1487)."""

import sqlalchemy as sa
from alembic import op

revision = "094_tribe_inbox"
down_revision = "093_recipient_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the inbox flags to files and the audience to separator sheets; nothing moves."""
    # Plain ADD COLUMN (no batch copy of the files table) works on SQLite and PostgreSQL alike.
    op.add_column("files", sa.Column("tribe_intake", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("files", sa.Column("assignment_pending", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_files_assignment_pending", "files", ["assignment_pending"])
    op.add_column("separator_sheets", sa.Column("audience", sa.String(16), nullable=False, server_default="person"))
    op.add_column("separator_sheets", sa.Column("recipient_ids", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the new columns."""
    with op.batch_alter_table("separator_sheets") as batch:
        batch.drop_column("recipient_ids")
        batch.drop_column("audience")
    op.drop_index("ix_files_assignment_pending", table_name="files")
    with op.batch_alter_table("files") as batch:
        batch.drop_column("assignment_pending")
        batch.drop_column("tribe_intake")
