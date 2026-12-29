"""A letter can also go out by e-mail through the letter service."""

import sqlalchemy as sa
from alembic import op

revision = "183_letter_delivery"
down_revision = "182_trashed_copies"
branch_labels = None
depends_on = None

_TABLE = "sent_letters"


def _has_column() -> bool:
    return "delivery" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add how a letter goes out. Every letter so far was printed."""
    if not _has_column():
        op.add_column(_TABLE, sa.Column("delivery", sa.String(12), nullable=False, server_default="print"))


def downgrade() -> None:
    """Remove the column."""
    if _has_column():
        op.drop_column(_TABLE, "delivery")
