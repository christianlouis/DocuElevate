"""Add pause state to user destinations (destination health, #1346)."""

import sqlalchemy as sa
from alembic import op

revision = "076_destination_pause_state"
down_revision = "075_file_destination_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_integrations", sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("user_integrations", sa.Column("paused_reason", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("user_integrations", "paused_reason")
    op.drop_column("user_integrations", "paused_at")
