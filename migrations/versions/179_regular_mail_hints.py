"""Hints about regular mail that did not arrive (#1947)."""

import sqlalchemy as sa
from alembic import op

revision = "179_regular_mail_hints"
down_revision = "176_earlier_corrections"
branch_labels = None
depends_on = None

_TABLE = "regular_mail_hints"


def upgrade() -> None:
    """Add one table. It fills up with the daily check; no document is changed."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=True),
        sa.Column("sender_key", sa.String(200), nullable=False),
        sa.Column("kind_key", sa.String(40), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sender", sa.String(200), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("rhythm", sa.String(10), nullable=False),
        sa.Column("last_day", sa.Date(), nullable=False),
        sa.Column("expected_on", sa.Date(), nullable=False),
        sa.Column("state", sa.String(8), server_default="open", nullable=False),
        sa.Column("ask_again_on", sa.Date(), nullable=True),
        sa.Column("asked", sa.Integer(), server_default="1", nullable=False),
        sa.Column("mailed_on", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("owner_id", "sender_key", "kind_key", name="uq_regular_mail_hints_series"),
    )
    for column in ("id", "owner_id", "file_id", "state"):
        op.create_index(f"ix_{_TABLE}_{column}", _TABLE, [column])


def downgrade() -> None:
    """Drop the table and with it which series people have ended."""
    op.drop_table(_TABLE)
