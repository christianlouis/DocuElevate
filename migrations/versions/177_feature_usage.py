"""Monthly counters for features that leave no other trace (#1933). Numbers only, nothing about a person."""

import sqlalchemy as sa
from alembic import op

revision = "177_feature_usage"
down_revision = "176_earlier_corrections"
branch_labels = None
depends_on = None

_TABLE = "feature_usage"


def upgrade() -> None:
    """Create the empty table."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("feature", sa.String(40), primary_key=True),
        sa.Column("month", sa.String(7), primary_key=True),
        sa.Column("uses", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_used_on", sa.Date(), nullable=False),
    )


def downgrade() -> None:
    """Drop the counters."""
    op.drop_table(_TABLE)
