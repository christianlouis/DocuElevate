"""When a date or payment was opened again, so that the run over earlier payments leaves it open (#1970)."""

import sqlalchemy as sa
from alembic import op

revision = "175_fact_reopened"
down_revision = "174_payment_kind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column; for facts that were opened again before, nothing is known."""
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("document_facts")}
    if "reopened_at" not in columns:
        op.add_column("document_facts", sa.Column("reopened_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Drop the column."""
    with op.batch_alter_table("document_facts") as batch:
        batch.drop_column("reopened_at")
