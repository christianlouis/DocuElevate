"""Per-account cloud OCR credentials (bring your own key)."""

import sqlalchemy as sa
from alembic import op

revision = "081_user_ocr_byok"
down_revision = "080_user_ai_byok"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_profiles", sa.Column("ocr_byok_provider", sa.String(20), nullable=True))
    op.add_column("user_profiles", sa.Column("ocr_byok_config", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_profiles", "ocr_byok_config")
    op.drop_column("user_profiles", "ocr_byok_provider")
