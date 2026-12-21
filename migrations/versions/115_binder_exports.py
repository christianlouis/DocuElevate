"""Print-ready year binders (#1619): one row per requested PDF, kept for 24 hours."""

import sqlalchemy as sa
from alembic import op

revision = "115_binder_exports"
down_revision = "117_integration_credentials_owner"
branch_labels = None
depends_on = None

TABLE = "binder_exports"


def upgrade() -> None:
    """Create ``binder_exports`` unless it exists."""
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("scope", sa.String(length=300), nullable=False),
        sa.Column("sort_order", sa.String(length=10), nullable=False),
        sa.Column("locale", sa.String(length=10), nullable=True),
        sa.Column("plan", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("file_path", sa.String(), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("document_count", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_binder_exports_id", TABLE, ["id"])
    op.create_index("ix_binder_exports_owner_id", TABLE, ["owner_id"])


def downgrade() -> None:
    """Drop the table again."""
    if TABLE not in sa.inspect(op.get_bind()).get_table_names():
        return
    op.drop_index("ix_binder_exports_owner_id", table_name=TABLE)
    op.drop_index("ix_binder_exports_id", table_name=TABLE)
    op.drop_table(TABLE)
