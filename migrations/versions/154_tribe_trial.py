"""Trial per Tribe (#1504): since when a Tribe can only read, and which reminder went out last."""

import sqlalchemy as sa
from alembic import op

revision = "154_tribe_trial"
down_revision = "152_merge_digest_and_subscriptions"
branch_labels = None
depends_on = None

_TABLE = "tribe_subscriptions"


def upgrade() -> None:
    """Add the two columns."""
    present = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "ended_at" not in present:
        op.add_column(_TABLE, sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True))
    if "reminder_stage" not in present:
        op.add_column(_TABLE, sa.Column("reminder_stage", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    """Drop them again."""
    op.drop_column(_TABLE, "reminder_stage")
    op.drop_column(_TABLE, "ended_at")
