"""The file as it was sent, next to the PDF made from it (#2107)."""

import sqlalchemy as sa
from alembic import op

revision = "217_sent_files"
down_revision = "214_missing_documents"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return "sent_file_path" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("files")}


def upgrade() -> None:
    """Add the column. It stays empty for existing documents."""
    if not _has_column():
        op.add_column("files", sa.Column("sent_file_path", sa.String(), nullable=True))


def downgrade() -> None:
    """Remove the column. The files stay in the folder of the originals."""
    if _has_column():
        op.drop_column("files", "sent_file_path")
