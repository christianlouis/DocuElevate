"""Own fonts for own letters."""

import sqlalchemy as sa
from alembic import op

revision = "188_letter_fonts"
down_revision = "187_letter_looks"
branch_labels = None
depends_on = None

_TABLE = "letter_fonts"


def upgrade() -> None:
    """Create the table."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("family", sa.String(255), nullable=False),
        sa.Column("bold_family", sa.String(255), nullable=False),
        sa.Column("regular", sa.LargeBinary(), nullable=False),
        sa.Column("bold", sa.LargeBinary(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_letter_fonts_owner_id", _TABLE, ["owner_id"])


def downgrade() -> None:
    """Remove the fonts."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
