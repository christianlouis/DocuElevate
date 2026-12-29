"""Keep who signed a document electronically and the level of the signature."""

import sqlalchemy as sa
from alembic import op

revision = "196_document_signatures"
down_revision = "193_signed_letters"
branch_labels = None
depends_on = None

_INDEX = "ix_files_signature_level"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns("files")}


def upgrade() -> None:
    """Add the two columns. They start empty."""
    there = _columns()
    if "signature_level" not in there:
        op.add_column("files", sa.Column("signature_level", sa.String(20), nullable=True))
        op.create_index(_INDEX, "files", ["signature_level"])
    if "signature_report" not in there:
        op.add_column("files", sa.Column("signature_report", sa.Text(), nullable=True))


def downgrade() -> None:
    """Remove the columns."""
    there = _columns()
    if "signature_report" in there:
        op.drop_column("files", "signature_report")
    if "signature_level" in there:
        op.drop_index(_INDEX, table_name="files")
        op.drop_column("files", "signature_level")
