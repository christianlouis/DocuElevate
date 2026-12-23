"""Usage and estimated cost per Tribe and day (#1506).

Documents that exist already are marked as counted, so reprocessing them later does not book them as new.
"""

import sqlalchemy as sa
from alembic import op

revision = "155_tribe_usage"
down_revision = "154_tribe_trial"
branch_labels = None
depends_on = None

_TABLE = "tribe_usage_daily"


def upgrade() -> None:
    """Create the daily table and the marker on documents."""
    inspector = sa.inspect(op.get_bind())
    if "usage_booked_at" not in {column["name"] for column in inspector.get_columns("files")}:
        op.add_column("files", sa.Column("usage_booked_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE files SET usage_booked_at = CURRENT_TIMESTAMP WHERE usage_booked_at IS NULL")
    if _TABLE in inspector.get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("tribe_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("owner_id", sa.String(255), nullable=False, server_default=""),
        sa.Column("service", sa.String(160), nullable=False),
        sa.Column("own_key", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("documents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cost_cents", sa.Float(), nullable=False, server_default="0"),
        sa.Column("unpriced", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("day", "tribe_id", "owner_id", "service", "own_key", name="uq_tribe_usage_daily_row"),
    )
    op.create_index("ix_tribe_usage_daily_tribe_day", _TABLE, ["tribe_id", "day"])


def downgrade() -> None:
    """Drop both again."""
    op.drop_table(_TABLE)
    op.drop_column("files", "usage_booked_at")
