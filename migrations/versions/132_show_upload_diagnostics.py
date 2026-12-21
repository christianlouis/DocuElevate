"""Add the per-account switch for the upload diagnostics button (off by default)."""

import sqlalchemy as sa
from alembic import op

revision = "132_show_upload_diagnostics"
down_revision = "131_embedding_model"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add user_profiles.show_upload_diagnostics; existing accounts start with it off."""
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("user_profiles")}
    if "show_upload_diagnostics" not in columns:
        op.add_column(
            "user_profiles",
            sa.Column("show_upload_diagnostics", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade() -> None:
    """Drop user_profiles.show_upload_diagnostics."""
    with op.batch_alter_table("user_profiles") as batch:
        batch.drop_column("show_upload_diagnostics")
