"""Store proposed splits of multi-letter scans (#1355)."""

import sqlalchemy as sa
from alembic import op

revision = "077_document_split_proposals"
down_revision = "076_destination_pause_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_split_proposals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("part_count", sa.Integer(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("detector_version", sa.Integer(), nullable=False),
        sa.Column("parts", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_document_split_proposals_id", "document_split_proposals", ["id"])
    op.create_index("ix_document_split_proposals_file_id", "document_split_proposals", ["file_id"], unique=True)
    op.create_index("ix_document_split_proposals_status", "document_split_proposals", ["status"])


def downgrade() -> None:
    op.drop_index("ix_document_split_proposals_status", table_name="document_split_proposals")
    op.drop_index("ix_document_split_proposals_file_id", table_name="document_split_proposals")
    op.drop_index("ix_document_split_proposals_id", table_name="document_split_proposals")
    op.drop_table("document_split_proposals")
