"""Which payment in the bank statement closed a payment reminder, and when it was booked (#1939)."""

import sqlalchemy as sa
from alembic import op

revision = "172_fact_paid_by_bank"
down_revision = "171_referrals"
branch_labels = None
depends_on = None

_TABLE = "document_facts"
_COLUMNS = (sa.Column("paid_on", sa.Date(), nullable=True), sa.Column("paid_line_id", sa.Integer(), nullable=True))


def upgrade() -> None:
    """Add the columns; no reminder counts as closed by a payment yet."""
    there = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for column in _COLUMNS:
        if column.name not in there:
            op.add_column(_TABLE, column.copy())


def downgrade() -> None:
    """Drop the columns; closed reminders stay closed."""
    with op.batch_alter_table(_TABLE) as batch:
        for column in _COLUMNS:
            batch.drop_column(column.name)
