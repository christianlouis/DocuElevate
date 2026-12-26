"""A split scan can stay a document of its own next to its letters."""

import sqlalchemy as sa
from alembic import op

revision = "181_keep_whole_scan"
down_revision = "180_page_turns"
branch_labels = None
depends_on = None

_TABLE = "document_split_proposals"


def _has_column() -> bool:
    return "keep_whole" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the switch. It is off for every scan that is already there."""
    if not _has_column():
        op.add_column(_TABLE, sa.Column("keep_whole", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    """Remove the switch."""
    if _has_column():
        op.drop_column(_TABLE, "keep_whole")
