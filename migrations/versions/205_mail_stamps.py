"""Time stamps of received mails (#2086)."""

import sqlalchemy as sa
from alembic import op

revision = "205_mail_stamps"
down_revision = "204_source_turns"
branch_labels = None
depends_on = None

_TABLE = "mail_stamps"


def upgrade() -> None:
    """Create the table, empty."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("mail_id", sa.Integer(), sa.ForeignKey("inbound_mails.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("token", sa.LargeBinary(), nullable=False),
        sa.Column("stamped_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("authority", sa.String(255), nullable=False),
        sa.Column("issuer_state", sa.String(12), nullable=False),
        sa.UniqueConstraint("mail_id"),
    )
    op.create_index("ix_mail_stamps_issuer_state", _TABLE, ["issuer_state"])


def downgrade() -> None:
    """Drop the table."""
    op.drop_table(_TABLE)
