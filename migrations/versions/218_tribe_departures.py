"""Remember which documents went along when somebody was removed from a Tribe (#2113)."""

import sqlalchemy as sa
from alembic import op

revision = "218_tribe_departures"
down_revision = "212_own_dates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the table, empty."""
    if sa.inspect(op.get_bind()).has_table("tribe_departures"):
        return
    op.create_table(
        "tribe_departures",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tribe_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("removed_by", sa.String(), nullable=True),
        sa.Column("file_ids", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_tribe_departures_id", "tribe_departures", ["id"])
    op.create_index("ix_tribe_departures_tribe_id", "tribe_departures", ["tribe_id"])
    op.create_index("ix_tribe_departures_user_id", "tribe_departures", ["user_id"])


def downgrade() -> None:
    """Drop the table."""
    op.drop_table("tribe_departures")
