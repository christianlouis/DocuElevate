"""Connect provider sign-ins (Google, Apple) to an existing profile (#1593)."""

import sqlalchemy as sa
from alembic import op

revision = "144_login_identities"
down_revision = "143_restore_time_defaults"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create login_identities."""
    if "login_identities" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "login_identities",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("provider", "subject", name="uq_login_identity_provider_subject"),
    )
    op.create_index("ix_login_identities_owner_id", "login_identities", ["owner_id"])


def downgrade() -> None:
    """Drop login_identities."""
    op.drop_index("ix_login_identities_owner_id", table_name="login_identities")
    op.drop_table("login_identities")
