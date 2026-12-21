"""Clients and grants for connecting assistants over MCP with OAuth (#1560)."""

import sqlalchemy as sa
from alembic import op

revision = "133_mcp_oauth"
down_revision = "132_show_upload_diagnostics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create mcp_oauth_clients and mcp_oauth_grants."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "mcp_oauth_clients" not in tables:
        op.create_table(
            "mcp_oauth_clients",
            sa.Column("client_id", sa.String(length=64), primary_key=True),
            sa.Column("client_name", sa.String(length=100), nullable=True),
            sa.Column("metadata_json", sa.Text(), nullable=False),
            sa.Column("client_secret", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_mcp_oauth_clients_created_at", "mcp_oauth_clients", ["created_at"])
    if "mcp_oauth_grants" not in tables:
        op.create_table(
            "mcp_oauth_grants",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("client_id", sa.String(length=64), nullable=False),
            sa.Column("client_name", sa.String(length=100), nullable=True),
            sa.Column("redirect_host", sa.String(length=255), nullable=False),
            sa.Column("scopes", sa.Text(), nullable=False),
            sa.Column("resource", sa.String(length=500), nullable=False),
            sa.Column("code_hash", sa.String(length=64), nullable=True),
            sa.Column("code_params", sa.Text(), nullable=True),
            sa.Column("code_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("code_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("access_hash", sa.String(length=64), nullable=True),
            sa.Column("access_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("refresh_hash", sa.String(length=64), nullable=True),
            sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("previous_refresh_hash", sa.String(length=64), nullable=True),
            sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        )
        for column in ("id", "owner_id", "client_id", "previous_refresh_hash"):
            op.create_index(f"ix_mcp_oauth_grants_{column}", "mcp_oauth_grants", [column])
        for column in ("code_hash", "access_hash", "refresh_hash"):
            op.create_index(f"ix_mcp_oauth_grants_{column}", "mcp_oauth_grants", [column], unique=True)


def downgrade() -> None:
    """Drop both tables; every connected assistant has to connect again."""
    op.drop_table("mcp_oauth_grants")
    op.drop_table("mcp_oauth_clients")
