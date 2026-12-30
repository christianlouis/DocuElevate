"""Let a member of a Tribe read all letters of another one."""

import sqlalchemy as sa
from alembic import op

revision = "203_reading_grants"
down_revision = "200_version_stamps"
branch_labels = None
depends_on = None

_TABLE = "reading_grants"


def upgrade() -> None:
    """Create the table, empty."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("giver_id", sa.String(), nullable=False),
        sa.Column("reader_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("giver_id", "reader_id", name="uq_reading_grants_giver_reader"),
    )
    for column in ("id", "giver_id", "reader_id"):
        op.create_index(f"ix_{_TABLE}_{column}", _TABLE, [column])


def downgrade() -> None:
    """Drop the table."""
    op.drop_table(_TABLE)
