"""How the pages of a source were turned before they were cut or merged (#2086)."""

import sqlalchemy as sa
from alembic import op

revision = "204_source_turns"
down_revision = "203_reading_grants"
branch_labels = None
depends_on = None

_TABLE = "document_sources"


def upgrade() -> None:
    """Add the column, empty. Nothing was turned separately before."""
    if "turns" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}:
        op.add_column(_TABLE, sa.Column("turns", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the column."""
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_column("turns")
