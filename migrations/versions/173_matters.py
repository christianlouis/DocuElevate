"""Matters (#1936): letters that belong together, and the numbers printed on letters."""

import sqlalchemy as sa
from alembic import op

revision = "173_matters"
down_revision = "172_fact_paid_by_bank"
branch_labels = None
depends_on = None

_MATTERS = "matters"
_LETTERS = "matter_documents"
_REFERENCES = "document_references"


def upgrade() -> None:
    """Add three tables. They fill up as letters arrive; no document is changed."""
    existing = sa.inspect(op.get_bind()).get_table_names()
    if _MATTERS not in existing:
        op.create_table(
            _MATTERS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=True),
            sa.Column("title", sa.String(300), nullable=False),
            sa.Column("title_source", sa.String(4), server_default="rule", nullable=False),
            sa.Column("counterparty", sa.String(200), nullable=True),
            sa.Column("counterparty_key", sa.String(200), nullable=True),
            sa.Column("state", sa.String(8), server_default="open", nullable=False),
            sa.Column("state_source", sa.String(4), server_default="rule", nullable=False),
            sa.Column("state_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("waiting_until", sa.Date(), nullable=True),
            sa.Column("done_reason", sa.String(8), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        for column in ("id", "owner_id", "counterparty_key", "state"):
            op.create_index(f"ix_{_MATTERS}_{column}", _MATTERS, [column])
    if _LETTERS not in existing:
        op.create_table(
            _LETTERS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("matter_id", sa.Integer(), sa.ForeignKey("matters.id", ondelete="CASCADE"), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("status", sa.String(8), server_default="linked", nullable=False),
            sa.Column("source", sa.String(4), server_default="rule", nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("direction", sa.String(3), server_default="in", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("matter_id", "file_id", name="uq_matter_documents_matter_file"),
        )
        for column in ("id", "matter_id", "file_id"):
            op.create_index(f"ix_{_LETTERS}_{column}", _LETTERS, [column])
        # A letter is in one matter at most.
        op.create_index(
            "uq_matter_documents_linked_file",
            _LETTERS,
            ["file_id"],
            unique=True,
            postgresql_where=sa.text("status = 'linked'"),
            sqlite_where=sa.text("status = 'linked'"),
        )
    if _REFERENCES not in existing:
        op.create_table(
            _REFERENCES,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("owner_id", sa.String(255), nullable=True),
            sa.Column("kind", sa.String(8), nullable=False),
            sa.Column("value", sa.String(200), nullable=False),
            sa.Column("value_key", sa.String(40), nullable=False),
            sa.Column("counterparty", sa.String(200), nullable=True),
            sa.Column("letter_date", sa.Date(), nullable=True),
            sa.Column("state", sa.String(8), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("file_id", "value_key", name="uq_document_references_file_value"),
        )
        for column in ("id", "file_id", "state"):
            op.create_index(f"ix_{_REFERENCES}_{column}", _REFERENCES, [column])
        op.create_index("ix_document_references_owner_value", _REFERENCES, ["owner_id", "value_key"])


def downgrade() -> None:
    """Drop the three tables; the letters themselves stay."""
    op.drop_table(_REFERENCES)
    op.drop_table(_LETTERS)
    op.drop_table(_MATTERS)
