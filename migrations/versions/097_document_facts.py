"""Document facts: due dates, deadlines, amounts and contract terms per document (#1523)."""

import sqlalchemy as sa
from alembic import op

revision = "097_document_facts"
down_revision = "096_plan_seats_currency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the facts table; no document has facts until extraction runs again."""
    if sa.inspect(op.get_bind()).has_table("document_facts"):
        return
    op.create_table(
        "document_facts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=True),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("amount_cents", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("payee", sa.String(200), nullable=True),
        sa.Column("iban", sa.Text(), nullable=True),
        sa.Column("payment_reference", sa.String(200), nullable=True),
        sa.Column("label", sa.String(200), nullable=False),
        sa.Column("evidence", sa.String(300), nullable=True),
        sa.Column("confidence", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False, server_default="open"),
        sa.Column("source", sa.String(4), nullable=False, server_default="ai"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    for column in ("id", "file_id", "owner_id", "due_date", "status"):
        op.create_index(f"ix_document_facts_{column}", "document_facts", [column])


def downgrade() -> None:
    """Drop the facts."""
    op.drop_table("document_facts")
