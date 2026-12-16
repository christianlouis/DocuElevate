"""Review decision on split proposals (admin page /admin/document-splits)."""

import sqlalchemy as sa
from alembic import op

revision = "086_split_proposal_review"
down_revision = "085_user_ui_design"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document_split_proposals", sa.Column("review", sa.String(20), nullable=True))
    op.add_column("document_split_proposals", sa.Column("reviewed_by", sa.String(255), nullable=True))
    op.add_column("document_split_proposals", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_document_split_proposals_review", "document_split_proposals", ["review"])


def downgrade() -> None:
    op.drop_index("ix_document_split_proposals_review", table_name="document_split_proposals")
    op.drop_column("document_split_proposals", "reviewed_at")
    op.drop_column("document_split_proposals", "reviewed_by")
    op.drop_column("document_split_proposals", "review")
