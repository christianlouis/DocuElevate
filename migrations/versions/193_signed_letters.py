"""Keep what is known about the signed version of an own letter."""

import sqlalchemy as sa
from alembic import op

revision = "193_signed_letters"
down_revision = "192_cancellations"
branch_labels = None
depends_on = None


def _there() -> bool:
    return "signed_report" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("letter_drafts")}


def upgrade() -> None:
    """Add the column. It starts empty."""
    if not _there():
        op.add_column("letter_drafts", sa.Column("signed_report", sa.Text(), nullable=True))


def downgrade() -> None:
    """Remove the column."""
    if _there():
        op.drop_column("letter_drafts", "signed_report")
