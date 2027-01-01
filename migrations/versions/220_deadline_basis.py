"""Document facts: how a deadline that starts with the delivery of a letter was counted (#1942)."""

import sqlalchemy as sa
from alembic import op

revision = "220_deadline_basis"
down_revision = "215_letter_proofs"
branch_labels = None
depends_on = None


def _present() -> bool:
    return "basis" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("document_facts")}


def upgrade() -> None:
    """Add the column, empty."""
    if not _present():
        with op.batch_alter_table("document_facts") as table:
            table.add_column(sa.Column("basis", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the column. The dates stay."""
    if _present():
        with op.batch_alter_table("document_facts") as table:
            table.drop_column("basis")
