"""Separator sheets that name a recipient, and the recipients of a document (#1487)."""

import sqlalchemy as sa
from alembic import op

revision = "092_separator_sheet_recipients"
down_revision = "091_pdf_password_preference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the sheet register and the recipient set; existing documents keep no recipients."""
    op.create_table(
        "separator_sheets",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("tribe_id", sa.String(64), sa.ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("recipient_id", sa.String(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("first_used_file_id", sa.Integer(), nullable=True),
        sa.Column("first_used_at", sa.DateTime(timezone=True), nullable=True),
    )
    for column in ("tenant_id", "tribe_id", "recipient_id", "created_by"):
        op.create_index(f"ix_separator_sheets_{column}", "separator_sheets", [column])
    op.create_table(
        "document_recipients",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("tribe_id", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("sheet_id", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("file_id", "user_id", name="uq_document_recipients_file_user"),
    )
    op.create_index("ix_document_recipients_id", "document_recipients", ["id"])
    op.create_index("ix_document_recipients_file_id", "document_recipients", ["file_id"])
    op.create_index("ix_document_recipients_user_id", "document_recipients", ["user_id"])


def downgrade() -> None:
    """Drop the recipient set and the sheet register."""
    op.drop_table("document_recipients")
    op.drop_table("separator_sheets")
