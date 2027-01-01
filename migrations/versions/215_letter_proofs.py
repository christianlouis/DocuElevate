"""Letters a person posted without DocuElevate, with the day, the number and the scanned receipt (#1945)."""

import sqlalchemy as sa
from alembic import op

revision = "215_letter_proofs"
down_revision = "214_missing_documents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the table, empty."""
    if sa.inspect(op.get_bind()).has_table("letter_proofs"):
        return
    op.create_table(
        "letter_proofs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("proof_file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("way", sa.String(8), nullable=False),
        sa.Column("sent_on", sa.Date(), nullable=False),
        sa.Column("tracking_code", sa.String(40), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    for column in ("id", "owner_id", "file_id", "proof_file_id"):
        op.create_index(f"ix_letter_proofs_{column}", "letter_proofs", [column])


def downgrade() -> None:
    """Drop the table."""
    op.drop_table("letter_proofs")
