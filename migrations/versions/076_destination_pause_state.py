"""Add pause state to user destinations (destination health, #1346)."""

import sqlalchemy as sa
from alembic import op

revision = "076_destination_pause_state"
down_revision = "075_file_destination_links"
branch_labels = None
depends_on = None

_TABLE = "user_integrations"


def _columns() -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return None
    return {column["name"] for column in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    columns = _columns()
    if columns is None:
        return
    if "paused_at" not in columns:
        op.add_column(_TABLE, sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True))
    if "paused_reason" not in columns:
        op.add_column(_TABLE, sa.Column("paused_reason", sa.String(20), nullable=True))


def downgrade() -> None:
    columns = _columns()
    if columns is None:
        return
    if "paused_reason" in columns:
        op.drop_column(_TABLE, "paused_reason")
    if "paused_at" in columns:
        op.drop_column(_TABLE, "paused_at")
