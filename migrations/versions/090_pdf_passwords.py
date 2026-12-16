"""Store encrypted PDF passwords scoped to their document owner."""

import sqlalchemy as sa
from alembic import op

revision = "090_pdf_passwords"
down_revision = "089_ai_quality_level"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the vault without assigning existing documents any password."""
    op.create_table(
        "pdf_passwords",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("password_encrypted", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("use_count", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("owner_id", "label", name="uq_pdf_passwords_owner_label"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_pdf_passwords_owner_id", "pdf_passwords", ["owner_id"])


def downgrade() -> None:
    """Remove saved credentials without changing any document."""
    op.drop_table("pdf_passwords")
