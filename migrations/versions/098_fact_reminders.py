"""Reminder timestamps on document facts (#1525)."""

import sqlalchemy as sa
from alembic import op

revision = "098_fact_reminders"
down_revision = "097_document_facts"
branch_labels = None
depends_on = None

_COLUMNS = ("reminded_7d", "reminded_1d", "reminded_due", "reminded_overdue")


def upgrade() -> None:
    """Add the four reminder timestamps; existing facts have had no reminder."""
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("document_facts")}
    for name in _COLUMNS:
        if name not in existing:
            op.add_column("document_facts", sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Drop the reminder timestamps."""
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("document_facts")}
    with op.batch_alter_table("document_facts") as batch:
        for name in _COLUMNS:
            if name in existing:
                batch.drop_column(name)
