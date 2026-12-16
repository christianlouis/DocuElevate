"""Remember the chosen metadata extraction level, without storing model names."""

import sqlalchemy as sa
from alembic import op

revision = "089_ai_quality_level"
down_revision = "088_delivery_override"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Existing documents inherit the configured default."""
    op.add_column("files", sa.Column("ai_quality_level", sa.String(30), nullable=True))


def downgrade() -> None:
    """Discard the last choice."""
    op.drop_column("files", "ai_quality_level")
