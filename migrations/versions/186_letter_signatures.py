"""The picture of a person's signature for own letters."""

import sqlalchemy as sa
from alembic import op

revision = "186_letter_signatures"
down_revision = "185_address_check"
branch_labels = None
depends_on = None

_TABLE = "letter_signatures"


def upgrade() -> None:
    """Create the table. The picture is stored encrypted."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("picture_encrypted", sa.Text(), nullable=False),
        sa.Column("width_mm", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_letter_signatures_owner_id", _TABLE, ["owner_id"], unique=True)


def downgrade() -> None:
    """Remove the pictures."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
