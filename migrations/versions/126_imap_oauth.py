"""OAuth sign-in for per-user IMAP accounts (#1704)."""

import sqlalchemy as sa
from alembic import op

revision = "126_imap_oauth"
down_revision = "125_user_unlimited_destinations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add auth type and encrypted token columns; allow accounts without a password."""
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("user_imap_accounts")}
    with op.batch_alter_table("user_imap_accounts") as batch:
        if "auth_type" not in columns:
            batch.add_column(sa.Column("auth_type", sa.String(32), nullable=False, server_default="password"))
        if "oauth_refresh_token" not in columns:
            batch.add_column(sa.Column("oauth_refresh_token", sa.Text(), nullable=True))
        if "oauth_access_token" not in columns:
            batch.add_column(sa.Column("oauth_access_token", sa.Text(), nullable=True))
        if "oauth_token_expires_at" not in columns:
            batch.add_column(sa.Column("oauth_token_expires_at", sa.DateTime(timezone=True), nullable=True))
        batch.alter_column("password", existing_type=sa.String(1024), nullable=True)


def downgrade() -> None:
    """Remove OAuth accounts' columns again; OAuth accounts get an empty password so the column can be NOT NULL."""
    op.execute("UPDATE user_imap_accounts SET password = '' WHERE password IS NULL")
    with op.batch_alter_table("user_imap_accounts") as batch:
        batch.alter_column("password", existing_type=sa.String(1024), nullable=False)
        batch.drop_column("oauth_token_expires_at")
        batch.drop_column("oauth_access_token")
        batch.drop_column("oauth_refresh_token")
        batch.drop_column("auth_type")
