"""Mailboxes that are read from a chosen day on, and their own AI switch (#1536)."""

import sqlalchemy as sa
from alembic import op

revision = "165_mailbox_collect"
down_revision = "160_tribe_routing_changes"
branch_labels = None
depends_on = None

_TABLE = "user_imap_accounts"


def upgrade() -> None:
    """Add the columns; every existing mailbox keeps being read as before."""
    there = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "collect_since" not in there:
        op.add_column(_TABLE, sa.Column("collect_since", sa.DateTime(timezone=True), nullable=True))
    if "ai_processing" not in there:
        op.add_column(_TABLE, sa.Column("ai_processing", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    """Pause the mailboxes that were read from a chosen day on, then drop the columns.

    Without the day the older code would read such a mailbox in full.
    """
    op.execute(sa.text("UPDATE user_imap_accounts SET is_active = false WHERE collect_since IS NOT NULL"))
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_column("ai_processing")
        batch.drop_column("collect_since")
