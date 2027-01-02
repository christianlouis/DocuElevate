"""Remember sign-ins, known browsers and security-relevant changes for the sign-in warnings."""

import sqlalchemy as sa
from alembic import op

revision = "222_security_events"
down_revision = "220_deadline_basis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add both tables, empty."""
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("login_devices"):
        op.create_table(
            "login_devices",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("device_hash", sa.String(64), nullable=False),
            sa.Column("device_info", sa.String(255), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("owner_id", "device_hash", name="uq_login_device_owner_hash"),
        )
        for name in ("id", "owner_id", "last_seen_at"):
            op.create_index(f"ix_login_devices_{name}", "login_devices", [name])
    if not inspector.has_table("security_events"):
        op.create_table(
            "security_events",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("kind", sa.String(40), nullable=False),
            sa.Column("owner_id", sa.String(), nullable=True),
            sa.Column("actor", sa.String(255), nullable=True),
            sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("method", sa.String(64), nullable=True),
            sa.Column("ip_address", sa.String(64), nullable=True),
            sa.Column("device_info", sa.String(255), nullable=True),
            sa.Column("known_device", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("network", sa.String(255), nullable=True),
            sa.Column("country", sa.String(2), nullable=True),
            sa.Column("details", sa.Text(), nullable=True),
            sa.Column("reasons", sa.Text(), nullable=True),
            sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True),
        )
        for name in ("id", "created_at", "kind", "owner_id", "handled_at", "alerted_at"):
            op.create_index(f"ix_security_events_{name}", "security_events", [name])


def downgrade() -> None:
    """Remove both tables."""
    op.drop_table("security_events")
    op.drop_table("login_devices")
