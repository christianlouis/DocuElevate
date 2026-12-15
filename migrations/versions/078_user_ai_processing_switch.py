"""Per-account switch for AI processing (user_profiles.ai_processing_enabled)."""

import sqlalchemy as sa
from alembic import op

revision = "078_user_ai_processing_switch"
down_revision = "077_document_split_proposals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_profiles", sa.Column("ai_processing_enabled", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_profiles", "ai_processing_enabled")
