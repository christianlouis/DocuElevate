"""Trash for deleted documents (#1706)."""

import sqlalchemy as sa
from alembic import op

revision = "127_file_trash"
down_revision = "126_imap_oauth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add files.deleted_at (indexed) and files.deleted_by."""
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("files")}
    with op.batch_alter_table("files") as batch:
        if "deleted_at" not in columns:
            batch.add_column(sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
            batch.create_index("ix_files_deleted_at", ["deleted_at"])
        if "deleted_by" not in columns:
            batch.add_column(sa.Column("deleted_by", sa.String(), nullable=True))


def downgrade() -> None:
    """Drop the trash columns; documents in the trash become visible again."""
    with op.batch_alter_table("files") as batch:
        batch.drop_index("ix_files_deleted_at")
        batch.drop_column("deleted_by")
        batch.drop_column("deleted_at")
