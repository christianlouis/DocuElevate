"""Remember explicit per-account consent to save successful PDF passwords."""

import sqlalchemy as sa
from alembic import op

revision = "091_pdf_password_preference"
down_revision = "090_pdf_passwords"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Existing accounts start with no automatic saving."""
    op.create_table(
        "pdf_password_preferences",
        sa.Column("owner_id", sa.String(), primary_key=True),
        sa.Column("auto_save", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    """Forget the opt-in without changing encrypted credentials."""
    op.drop_table("pdf_password_preferences")
