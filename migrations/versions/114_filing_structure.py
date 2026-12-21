"""Recommended filing structure (#1617): a choice per person and a Tribe default."""

import sqlalchemy as sa
from alembic import op

revision = "114_filing_structure"
down_revision = "111_contracts"
branch_labels = None
depends_on = None

TABLES = ("user_profiles", "tribe_settings")


def upgrade() -> None:
    """Add ``filing_structure`` (NULL = not chosen) where it does not exist yet."""
    inspector = sa.inspect(op.get_bind())
    for table in TABLES:
        if "filing_structure" not in {c["name"] for c in inspector.get_columns(table)}:
            with op.batch_alter_table(table) as batch:
                batch.add_column(sa.Column("filing_structure", sa.String(length=20), nullable=True))


def downgrade() -> None:
    """Drop the columns again."""
    inspector = sa.inspect(op.get_bind())
    for table in TABLES:
        if "filing_structure" in {c["name"] for c in inspector.get_columns(table)}:
            with op.batch_alter_table(table) as batch:
                batch.drop_column("filing_structure")
