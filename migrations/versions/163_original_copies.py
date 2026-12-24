"""External copies of new originals (#1829)."""

import sqlalchemy as sa
from alembic import op

revision = "163_original_copies"
down_revision = "164_login_identity_username"
branch_labels = None
depends_on = None

_TABLE = "original_copies"


def upgrade() -> None:
    """Create the table. It stays empty until ORIGINAL_COPY_DESTINATION is set."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("source_path", sa.String(1024), nullable=False),
        sa.Column("destination", sa.String(20), nullable=False),
        sa.Column("bucket", sa.String(255), nullable=False),
        sa.Column("object_key", sa.String(1024), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("copied_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_original_copies_document_id", _TABLE, ["document_id"], unique=True)


def downgrade() -> None:
    """Drop the table. The external objects stay where they are."""
    op.drop_table(_TABLE)
