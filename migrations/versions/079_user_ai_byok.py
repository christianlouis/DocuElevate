"""Per-account AI key and model (bring your own key)."""

import sqlalchemy as sa
from alembic import op

revision = "079_user_ai_byok"
down_revision = "078_user_ai_processing_switch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_profiles", sa.Column("ai_byok_provider", sa.String(20), nullable=True))
    op.add_column("user_profiles", sa.Column("ai_byok_model", sa.String(100), nullable=True))
    op.add_column("user_profiles", sa.Column("ai_byok_api_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_profiles", "ai_byok_api_key")
    op.drop_column("user_profiles", "ai_byok_model")
    op.drop_column("user_profiles", "ai_byok_provider")
