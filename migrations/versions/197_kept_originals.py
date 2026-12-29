"""The received file of a deleted stack can stay as proof for its letters (#2083)."""

import sqlalchemy as sa
from alembic import op

revision = "197_kept_originals"
down_revision = "194_send_documents"
branch_labels = None
depends_on = None

_INDEX = "ix_files_kept_as_proof_at"


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _has_index() -> bool:
    return _INDEX in {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("files")}


def upgrade() -> None:
    """Add both columns. No existing document or mail changes."""
    if "kept_as_proof_at" not in _columns("files"):
        op.add_column("files", sa.Column("kept_as_proof_at", sa.DateTime(timezone=True), nullable=True))
    if not _has_index():
        op.create_index(_INDEX, "files", ["kept_as_proof_at"])
    if "document_deleted" not in _columns("inbound_mails"):
        op.add_column(
            "inbound_mails", sa.Column("document_deleted", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    """Remove the columns. Kept originals then sit in the trash again and go with the next purge."""
    if "document_deleted" in _columns("inbound_mails"):
        op.drop_column("inbound_mails", "document_deleted")
    if _has_index():
        op.drop_index(_INDEX, table_name="files")
    if "kept_as_proof_at" in _columns("files"):
        op.drop_column("files", "kept_as_proof_at")
