"""The Tribe an upload moves into once its privacy checks are done (#1844)."""

import sqlalchemy as sa
from alembic import op

revision = "158_filing_tribe"
down_revision = "157_inbound_mail"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column. Existing documents stay where they are."""
    if "filing_tribe_id" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("files")}:
        op.add_column("files", sa.Column("filing_tribe_id", sa.String(64), nullable=True))


def downgrade() -> None:
    """Drop the column. Documents that already moved stay in their Tribe."""
    op.drop_column("files", "filing_tribe_id")
