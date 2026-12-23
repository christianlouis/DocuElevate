"""The account's choice between the classic and the new web interface (#1748)."""

import sqlalchemy as sa
from alembic import op

revision = "156_preferred_interface"
down_revision = "148_app_welcomes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add user_profiles.preferred_interface; NULL follows the instance setting."""
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("user_profiles")}
    if "preferred_interface" not in columns:
        op.add_column("user_profiles", sa.Column("preferred_interface", sa.String(10), nullable=True))


def downgrade() -> None:
    """Drop user_profiles.preferred_interface."""
    with op.batch_alter_table("user_profiles") as batch_op:
        batch_op.drop_column("preferred_interface")
