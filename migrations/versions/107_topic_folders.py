"""Own topic folders per person and per Tribe (#1609)."""

import sqlalchemy as sa
from alembic import op

revision = "107_topic_folders"
down_revision = "106_retire_evernote"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return {"__missing__"}
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    """Add the nullable list columns; NULL means "no list", which keeps today's behaviour."""
    for table in ("user_profiles", "tribe_settings"):
        columns = _columns(table)
        if "__missing__" not in columns and "topic_folders" not in columns:
            op.add_column(table, sa.Column("topic_folders", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the list columns."""
    for table in ("tribe_settings", "user_profiles"):
        if "topic_folders" in _columns(table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column("topic_folders")
