"""Remember which accounts allow the AI key with data sharing for training (#1555)."""

import sqlalchemy as sa
from alembic import op

revision = "140_ai_training_allowed"
down_revision = "139_delivery_suppressed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add user_profiles.ai_training_allowed; NULL means the account did not allow it."""
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("user_profiles")}
    if "ai_training_allowed" not in columns:
        op.add_column("user_profiles", sa.Column("ai_training_allowed", sa.Boolean(), nullable=True))


def downgrade() -> None:
    """Drop user_profiles.ai_training_allowed."""
    op.drop_column("user_profiles", "ai_training_allowed")
