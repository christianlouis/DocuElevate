"""Page turns a person chose for a scan."""

import sqlalchemy as sa
from alembic import op

revision = "180_page_turns"
down_revision = "178_letter_drafts"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return "page_turns" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("files")}


def upgrade() -> None:
    """Add the nullable column. NULL keeps the automatic orientation."""
    if not _has_column():
        op.add_column("files", sa.Column("page_turns", sa.Text(), nullable=True))


def downgrade() -> None:
    """Remove the column."""
    if _has_column():
        op.drop_column("files", "page_turns")
