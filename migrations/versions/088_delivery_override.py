"""Remember the delivery mode selected for a single upload step."""

import sqlalchemy as sa
from alembic import op

revision = "088_delivery_override"
down_revision = "087_status_step_file"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Retain the destination's normal policy for existing steps."""
    op.add_column("file_processing_steps", sa.Column("delivery_override", sa.String(16), nullable=True))


def downgrade() -> None:
    """Remove only the per-delivery choice."""
    op.drop_column("file_processing_steps", "delivery_override")
