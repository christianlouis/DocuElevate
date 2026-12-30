"""Every version of a document's file, and the documents it was made from (#2082)."""

import sqlalchemy as sa
from alembic import op

revision = "198_document_versions"
down_revision = "196_document_signatures"
branch_labels = None
depends_on = None

_VERSIONS = "document_versions"
_SOURCES = "document_sources"
_COLUMNS = (("files", "page_turns_by", sa.String(255)), ("document_merge_proposals", "merged_sources", sa.Text()))


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    """Create both tables, empty. No existing document changes."""
    if _VERSIONS not in _tables():
        op.create_table(
            _VERSIONS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("number", sa.Integer(), nullable=False),
            sa.Column("kind", sa.String(10), nullable=False),
            sa.Column("path", sa.String(1024), nullable=True),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("size_bytes", sa.BigInteger(), nullable=True),
            sa.Column("media_type", sa.String(255), nullable=False),
            sa.Column("made_from", sa.Integer(), nullable=True),
            sa.Column("steps", sa.Text(), nullable=False),
            sa.Column("program", sa.String(40), nullable=False),
            sa.Column("made_by", sa.String(255), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("file_id", "number", name="uq_document_versions_file_number"),
        )
        op.create_index("ix_document_versions_path", _VERSIONS, ["path"])
        op.create_index("ix_document_versions_made_by", _VERSIONS, ["made_by"])
    if _SOURCES not in _tables():
        op.create_table(
            _SOURCES,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("source_file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("source_version", sa.Integer(), nullable=True),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("pages", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("file_id", "position", name="uq_document_sources_file_position"),
        )
        op.create_index("ix_document_sources_source_file_id", _SOURCES, ["source_file_id"])
    for table, name, kind in _COLUMNS:
        if name not in _columns(table):
            op.add_column(table, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    """Drop the tables and columns. The files of the versions stay in the folder ``versions``."""
    for table, name, _kind in _COLUMNS:
        if name in _columns(table):
            op.drop_column(table, name)
    op.drop_table(_SOURCES)
    op.drop_table(_VERSIONS)
