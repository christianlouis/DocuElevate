"""Page numbering check and rescans that supersede incomplete files (#1399)."""

import sqlalchemy as sa
from alembic import op

revision = "104_page_completeness"
down_revision = "103_scan_archive"
branch_labels = None
depends_on = None

FK_NAME = "fk_files_superseded_by_id"


def upgrade() -> None:
    """Add the completeness verdict and the superseded-by link to files.

    Plain ``ADD COLUMN`` keeps SQLite from rebuilding the large files table. SQLite
    gets no foreign key constraint for the link; the application clears it itself.
    """
    op.add_column("files", sa.Column("page_completeness", sa.String(20), nullable=True))
    op.add_column("files", sa.Column("page_completeness_detail", sa.Text(), nullable=True))
    op.add_column("files", sa.Column("superseded_by_id", sa.Integer(), nullable=True))
    op.add_column("files", sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True))
    if op.get_bind().dialect.name != "sqlite":
        op.create_foreign_key(FK_NAME, "files", "files", ["superseded_by_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_files_page_completeness", "files", ["page_completeness"])
    op.create_index("ix_files_superseded_by_id", "files", ["superseded_by_id"])


def downgrade() -> None:
    """Drop the four columns."""
    op.drop_index("ix_files_superseded_by_id", table_name="files")
    op.drop_index("ix_files_page_completeness", table_name="files")
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint(FK_NAME, "files", type_="foreignkey")
    with op.batch_alter_table("files") as batch:
        batch.drop_column("superseded_at")
        batch.drop_column("superseded_by_id")
        batch.drop_column("page_completeness_detail")
        batch.drop_column("page_completeness")
