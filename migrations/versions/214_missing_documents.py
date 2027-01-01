"""What a person said about missing documents, and where the letters of a sender are downloaded (#1948, #1951)."""

import sqlalchemy as sa
from alembic import op

revision = "214_missing_documents"
down_revision = "218_tribe_departures"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create both tables, empty."""
    present = set(sa.inspect(op.get_bind()).get_table_names())
    if "missing_document_notes" not in present:
        op.create_table(
            "missing_document_notes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("entry", sa.String(200), nullable=False),
            sa.Column("state", sa.String(12), nullable=False),
            sa.Column("upload_hash", sa.String(64), nullable=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("owner_id", "entry", name="uq_missing_document_notes_entry"),
        )
        op.create_index("ix_missing_document_notes_upload_hash", "missing_document_notes", ["upload_hash"])
        op.create_index("ix_missing_document_notes_file_id", "missing_document_notes", ["file_id"])
    if "sender_portals" not in present:
        op.create_table(
            "sender_portals",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("sender_key", sa.String(200), nullable=False),
            sa.Column("sender", sa.String(200), nullable=False),
            sa.Column("url", sa.String(500), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("owner_id", "sender_key", name="uq_sender_portals_sender"),
        )


def downgrade() -> None:
    """Drop both tables."""
    op.drop_table("sender_portals")
    op.drop_table("missing_document_notes")
