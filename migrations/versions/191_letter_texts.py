"""Own texts for letters, to use them again."""

import sqlalchemy as sa
from alembic import op

revision = "191_letter_texts"
down_revision = "190_letter_proxy"
branch_labels = None
depends_on = None

_TABLE = "letter_texts"


def upgrade() -> None:
    """Create the table."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("subject", sa.String(300), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("closing", sa.String(80), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_letter_texts_owner_id", _TABLE, ["owner_id"])


def downgrade() -> None:
    """Remove the texts."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
