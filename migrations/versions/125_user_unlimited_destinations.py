"""Per-account switch that lifts the storage-destination cap."""

import sqlalchemy as sa
from alembic import op

revision = "125_user_unlimited_destinations"
down_revision = "124_archive_sort"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add user_profiles.unlimited_destinations unless it exists."""
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("user_profiles")}
    if "unlimited_destinations" not in columns:
        with op.batch_alter_table("user_profiles") as batch:
            batch.add_column(
                sa.Column("unlimited_destinations", sa.Boolean(), nullable=False, server_default=sa.false())
            )


def downgrade() -> None:
    """Drop the column again."""
    with op.batch_alter_table("user_profiles") as batch:
        batch.drop_column("unlimited_destinations")
