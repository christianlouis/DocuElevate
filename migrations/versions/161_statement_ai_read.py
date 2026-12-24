"""What became of reading a bank statement with AI, asked for by a click (#1804)."""

import sqlalchemy as sa
from alembic import op

revision = "161_statement_ai_read"
down_revision = "159_intake_people"
branch_labels = None
depends_on = None

_TABLE = "financial_account_documents"
_COLUMNS = (sa.Column("ai_state", sa.String(12), nullable=True), sa.Column("ai_asked_at", sa.DateTime(timezone=True)))


def upgrade() -> None:
    """Add the columns; no statement counts as asked for."""
    there = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for column in _COLUMNS:
        if column.name not in there:
            op.add_column(_TABLE, column.copy())


def downgrade() -> None:
    """Drop the columns; the lines that were read stay."""
    with op.batch_alter_table(_TABLE) as batch:
        for column in _COLUMNS:
            batch.drop_column(column.name)
