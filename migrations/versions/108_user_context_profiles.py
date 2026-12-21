"""Context profile per person for agents (#1579)."""

import sqlalchemy as sa
from alembic import op

revision = "108_user_context_profiles"
down_revision = "107_topic_folders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table when it does not exist yet."""
    if "user_context_profiles" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "user_context_profiles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("calendar_ics_url", sa.Text(), nullable=True),
        sa.Column("employer", sa.String(length=200), nullable=True),
        sa.Column("employer_reimburses", sa.Text(), nullable=True),
        sa.Column("has_business", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("business_profit_method", sa.String(length=10), nullable=True),
        sa.Column("objects", sa.Text(), nullable=True),
        sa.Column("notes_for_agents", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_user_context_profiles_id", "user_context_profiles", ["id"])
    op.create_index("ix_user_context_profiles_owner_id", "user_context_profiles", ["owner_id"], unique=True)


def downgrade() -> None:
    """Drop the table."""
    if "user_context_profiles" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_index("ix_user_context_profiles_owner_id", table_name="user_context_profiles")
        op.drop_index("ix_user_context_profiles_id", table_name="user_context_profiles")
        op.drop_table("user_context_profiles")
