"""Keep the whole mail a document from a mailbox came with (#2118)."""

import sqlalchemy as sa
from alembic import op

revision = "207_keep_mails"
down_revision = "206_text_corrections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the switch per mailbox, off."""
    present = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("user_imap_accounts")}
    if "keep_mails" not in present:
        op.add_column(
            "user_imap_accounts", sa.Column("keep_mails", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    """Drop the switch."""
    with op.batch_alter_table("user_imap_accounts") as table:
        table.drop_column("keep_mails")
