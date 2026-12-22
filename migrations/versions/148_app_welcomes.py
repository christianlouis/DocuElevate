"""The way of an invited member into the app: app link, code by mail, one reminder (#1595)."""

import sqlalchemy as sa
from alembic import op

revision = "148_app_welcomes"
down_revision = "146_member_app_login"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create app_welcomes."""
    if "app_welcomes" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "app_welcomes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "invitation_id",
            sa.Integer(),
            sa.ForeignKey("tribe_invitations.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("link_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("locale", sa.String(10), nullable=False),
        sa.Column("clicked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("code_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("code_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("code_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reminded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    """Drop app_welcomes."""
    op.drop_table("app_welcomes")
