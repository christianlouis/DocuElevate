"""Tribe-level AI settings (#1431)."""

import sqlalchemy as sa
from alembic import op

revision = "082_tribe_ai_settings"
down_revision = "081_user_ocr_byok"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tribe_settings",
        sa.Column("tribe_id", sa.String(64), sa.ForeignKey("tribes.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("ai_default_enabled", sa.Boolean(), nullable=True),
        sa.Column("tribe_source_ai_policy", sa.String(20), nullable=False, server_default="default_on"),
        sa.Column("updated_by", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("tribe_settings")
