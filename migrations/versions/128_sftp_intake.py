"""Logins for the built-in SFTP intake service (#1707)."""

import sqlalchemy as sa
from alembic import op

revision = "128_sftp_intake"
down_revision = "127_file_trash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the sftp_credentials table."""
    if "sftp_credentials" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "sftp_credentials",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(length=255), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=True),
        sa.Column("public_key", sa.Text(), nullable=True),
        sa.Column("public_key_fingerprint", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_sftp_credentials_id", "sftp_credentials", ["id"])
    op.create_index("ix_sftp_credentials_owner_id", "sftp_credentials", ["owner_id"], unique=True)
    op.create_index("ix_sftp_credentials_username", "sftp_credentials", ["username"], unique=True)


def downgrade() -> None:
    """Drop the sftp_credentials table; every SFTP login stops working."""
    op.drop_index("ix_sftp_credentials_username", table_name="sftp_credentials")
    op.drop_index("ix_sftp_credentials_owner_id", table_name="sftp_credentials")
    op.drop_index("ix_sftp_credentials_id", table_name="sftp_credentials")
    op.drop_table("sftp_credentials")
