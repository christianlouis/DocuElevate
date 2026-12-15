"""Per-account UI design (theme) choice."""

import sqlalchemy as sa
from alembic import op

revision = "085_user_ui_design"
down_revision = "084_tribe_ai_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_profiles", sa.Column("preferred_design", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("user_profiles", "preferred_design")
