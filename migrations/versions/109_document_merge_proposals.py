"""Proposals to merge single-page scans into one document (#1394)."""

import sqlalchemy as sa
from alembic import op

revision = "109_document_merge_proposals"
down_revision = "108_user_context_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table when it does not exist yet."""
    if "document_merge_proposals" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "document_merge_proposals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(length=255), nullable=True),
        sa.Column("first_file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("merge_key", sa.String(length=500), nullable=False),
        sa.Column("file_ids", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="proposed"),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reasons", sa.Text(), nullable=True),
        sa.Column("merger_version", sa.Integer(), nullable=False),
        sa.Column("merged_file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("merged_path", sa.Text(), nullable=True),
        sa.Column("merged_filehash", sa.String(length=64), nullable=True),
        sa.Column("resolved_by", sa.String(length=255), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("merge_key", name="uq_document_merge_proposals_merge_key"),
    )
    op.create_index("ix_document_merge_proposals_id", "document_merge_proposals", ["id"])
    op.create_index("ix_document_merge_proposals_owner_id", "document_merge_proposals", ["owner_id"])
    op.create_index("ix_document_merge_proposals_first_file_id", "document_merge_proposals", ["first_file_id"])
    op.create_index("ix_document_merge_proposals_status", "document_merge_proposals", ["status"])
    op.create_index("ix_document_merge_proposals_merged_filehash", "document_merge_proposals", ["merged_filehash"])


def downgrade() -> None:
    """Drop the table."""
    if "document_merge_proposals" in sa.inspect(op.get_bind()).get_table_names():
        for name in ("merged_filehash", "status", "first_file_id", "owner_id", "id"):
            op.drop_index(f"ix_document_merge_proposals_{name}", table_name="document_merge_proposals")
        op.drop_table("document_merge_proposals")
