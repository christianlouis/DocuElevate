"""Scopes for API tokens (#1580). Existing tokens get ["*"] and behave as before."""

import sqlalchemy as sa
from alembic import op

revision = "119_api_token_scopes"
down_revision = "117_integration_credentials_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add api_tokens.scopes with the default ["*"]."""
    inspector = sa.inspect(op.get_bind())
    if "api_tokens" not in inspector.get_table_names():
        return
    columns = {c["name"] for c in inspector.get_columns("api_tokens")}
    if "scopes" not in columns:
        with op.batch_alter_table("api_tokens") as batch:
            batch.add_column(sa.Column("scopes", sa.Text(), nullable=False, server_default='["*"]'))


def downgrade() -> None:
    """Drop the column again."""
    with op.batch_alter_table("api_tokens") as batch:
        batch.drop_column("scopes")
