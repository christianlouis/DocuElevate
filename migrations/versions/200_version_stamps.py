"""Time stamps of edited versions (#2084)."""

import sqlalchemy as sa
from alembic import op

revision = "200_version_stamps"
down_revision = "198_document_versions"
branch_labels = None
depends_on = None

_TABLE = "version_stamps"
_VERSIONS = "document_versions"
_INDEX = "ix_document_versions_kind_created_at"


def upgrade() -> None:
    """Create the table, empty, and the index that finds the versions waiting for a stamp."""
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("number", sa.Integer(), nullable=False),
            sa.Column("record", sa.Text(), nullable=False),
            sa.Column("token", sa.LargeBinary(), nullable=False),
            sa.Column("stamped_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("authority", sa.String(255), nullable=False),
            sa.Column("issuer_state", sa.String(12), nullable=False),
            sa.UniqueConstraint("file_id", "number", name="uq_version_stamps_file_number"),
        )
        op.create_index("ix_version_stamps_issuer_state", _TABLE, ["issuer_state"])
    if _INDEX not in {index["name"] for index in inspector.get_indexes(_VERSIONS)}:
        op.create_index(_INDEX, _VERSIONS, ["kind", "created_at"])


def downgrade() -> None:
    """Drop the index and the table."""
    op.drop_index(_INDEX, table_name=_VERSIONS)
    op.drop_table(_TABLE)
