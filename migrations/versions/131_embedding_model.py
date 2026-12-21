"""Record which provider and model made each document embedding (#1711)."""

import sqlalchemy as sa
from alembic import op

revision = "131_embedding_model"
down_revision = "130_metadata_corrections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add files.embedding_model; existing vectors stay NULL and count as API vectors."""
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("files")}
    if "embedding_model" not in columns:
        op.add_column("files", sa.Column("embedding_model", sa.String(length=160), nullable=True))
    indexes = {index["name"] for index in inspector.get_indexes("files")}
    if "ix_files_embedding_model" not in indexes:
        op.create_index("ix_files_embedding_model", "files", ["embedding_model"])


def downgrade() -> None:
    """Drop files.embedding_model; the vectors themselves stay."""
    op.drop_index("ix_files_embedding_model", table_name="files")
    with op.batch_alter_table("files") as batch:
        batch.drop_column("embedding_model")
