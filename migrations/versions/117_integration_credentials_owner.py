"""Record whose credentials a destination uses (#1596)."""

import sqlalchemy as sa
from alembic import op

revision = "117_integration_credentials_owner"
down_revision = "116_financial_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add user_integrations.credentials_owner_id (NULL = the owner's own credentials)."""
    inspector = sa.inspect(op.get_bind())
    if "user_integrations" not in inspector.get_table_names():
        return
    columns = {c["name"] for c in inspector.get_columns("user_integrations")}
    if "credentials_owner_id" not in columns:
        with op.batch_alter_table("user_integrations") as batch:
            batch.add_column(sa.Column("credentials_owner_id", sa.String(), nullable=True))
            batch.create_index("ix_user_integrations_credentials_owner_id", ["credentials_owner_id"])


def downgrade() -> None:
    """Drop the column again."""
    with op.batch_alter_table("user_integrations") as batch:
        batch.drop_index("ix_user_integrations_credentials_owner_id")
        batch.drop_column("credentials_owner_id")
