"""Store links to delivered documents at their storage destinations."""

import sqlalchemy as sa
from alembic import op

revision = "075_file_destination_links"
down_revision = "074_imap_discovery_download_pipeline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "file_destination_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("destination", sa.String(100), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("file_id", "destination", name="uq_file_destination_link"),
    )
    op.create_index("ix_file_destination_links_id", "file_destination_links", ["id"])
    op.create_index("ix_file_destination_links_file_id", "file_destination_links", ["file_id"])


def downgrade() -> None:
    op.drop_index("ix_file_destination_links_file_id", table_name="file_destination_links")
    op.drop_index("ix_file_destination_links_id", table_name="file_destination_links")
    op.drop_table("file_destination_links")
