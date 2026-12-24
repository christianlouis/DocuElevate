"""Passkeys, authenticator codes and recovery codes of local accounts (#1710)."""

import sqlalchemy as sa
from alembic import op

revision = "166_second_factor"
down_revision = "164_login_identity_username"
branch_labels = None
depends_on = None

_TABLES = ("login_tickets", "local_user_passkeys", "local_user_recovery_codes", "local_user_totp")


def _account(nullable: bool = False) -> sa.Column:
    return sa.Column(
        "local_user_id", sa.Integer(), sa.ForeignKey("local_users.id", ondelete="CASCADE"), nullable=nullable
    )


def _time(name: str, **options: object) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **options)


def upgrade() -> None:
    """Create the four tables; existing ones are left alone."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "local_user_totp" not in tables:
        op.create_table(
            "local_user_totp",
            sa.Column("id", sa.Integer(), primary_key=True),
            _account(),
            sa.Column("secret_encrypted", sa.Text(), nullable=False),
            _time("confirmed_at"),
            sa.Column("last_used_step", sa.Integer()),
            sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
            _time("locked_until"),
            _time("created_at", server_default=sa.func.now()),
            sa.UniqueConstraint("local_user_id"),
        )
    if "local_user_recovery_codes" not in tables:
        op.create_table(
            "local_user_recovery_codes",
            sa.Column("id", sa.Integer(), primary_key=True),
            _account(),
            sa.Column("code_hash", sa.String(64), nullable=False),
            _time("used_at"),
        )
        op.create_index("ix_local_user_recovery_codes_local_user_id", "local_user_recovery_codes", ["local_user_id"])
    if "local_user_passkeys" not in tables:
        op.create_table(
            "local_user_passkeys",
            sa.Column("id", sa.Integer(), primary_key=True),
            _account(),
            sa.Column("credential_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("credential_id", sa.Text(), nullable=False),
            sa.Column("public_key", sa.Text(), nullable=False),
            sa.Column("user_handle", sa.String(128), nullable=False),
            sa.Column("sign_count", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("name", sa.String(80), nullable=False),
            _time("created_at", server_default=sa.func.now()),
            _time("last_used_at"),
        )
        op.create_index("ix_local_user_passkeys_local_user_id", "local_user_passkeys", ["local_user_id"])
    if "login_tickets" not in tables:
        op.create_table(
            "login_tickets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("purpose", sa.String(24), nullable=False),
            _account(nullable=True),
            sa.Column("payload", sa.Text()),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            _time("expires_at", nullable=False),
        )
        op.create_index("ix_login_tickets_local_user_id", "login_tickets", ["local_user_id"])
        op.create_index("ix_login_tickets_expires_at", "login_tickets", ["expires_at"])


def downgrade() -> None:
    """Drop the tables. Everybody then signs in with the password alone again."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    for table in _TABLES:
        if table in tables:
            op.drop_table(table)
