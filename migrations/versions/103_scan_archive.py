"""Track independently validated PDF/A-2u copies of scanned documents."""

import sqlalchemy as sa
from alembic import op

revision = "103_scan_archive"
down_revision = "102_demo_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Leave every existing document untouched."""
    op.add_column("files", sa.Column("scan_archive_path", sa.String(), nullable=True))


def downgrade() -> None:
    """Remove only the database pointer, retaining the actual archive."""
    op.drop_column("files", "scan_archive_path")
