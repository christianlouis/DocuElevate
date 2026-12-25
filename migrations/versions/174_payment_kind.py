"""How a payment was made and how a contract is paid, for reminders to change a standing order."""

import sqlalchemy as sa
from alembic import op

revision = "174_payment_kind"
down_revision = "173_matters"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("bank_lines", sa.Column("payment_kind", sa.String(16), nullable=True)),
    ("contracts", sa.Column("payment_kind", sa.String(16), nullable=True)),
    ("document_facts", sa.Column("reminded_change", sa.DateTime(timezone=True), nullable=True)),
)


def upgrade() -> None:
    """Add the columns; for payments that are already stored the kind stays unknown until the bank names it again."""
    inspector = sa.inspect(op.get_bind())
    for table, column in _COLUMNS:
        if column.name not in {existing["name"] for existing in inspector.get_columns(table)}:
            op.add_column(table, column.copy())


def downgrade() -> None:
    """Drop the columns."""
    for table, column in _COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.drop_column(column.name)
