"""Templates for own letters that a person saved under an own name."""

import sqlalchemy as sa
from alembic import op

revision = "187_letter_looks"
down_revision = "186_letter_signatures"
branch_labels = None
depends_on = None

_TABLE = "letter_looks"


def upgrade() -> None:
    """Create the table."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("choices", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("owner_id", "name", name="uq_letter_looks_owner_name"),
    )
    op.create_index("ix_letter_looks_owner_id", _TABLE, ["owner_id"])


def downgrade() -> None:
    """Remove the table."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
