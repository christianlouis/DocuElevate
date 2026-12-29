"""Follow a cancellation until it is confirmed."""

import sqlalchemy as sa
from alembic import op

revision = "192_cancellations"
down_revision = "191_letter_texts"
branch_labels = None
depends_on = None

_TABLE = "letter_drafts"
_INDEX = "ix_letter_drafts_confirmed_file_id"
_KEY = "fk_letter_drafts_confirmed_file_id"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the columns. All of them start empty."""
    if "confirm_by" in _columns():
        return
    op.add_column(_TABLE, sa.Column("confirm_by", sa.Date(), nullable=True))
    op.add_column(_TABLE, sa.Column("confirm_reminded", sa.Date(), nullable=True))
    op.add_column(_TABLE, sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(_TABLE, sa.Column("confirmed_file_id", sa.Integer(), nullable=True))
    # SQLite cannot add a key to a table that exists, and copying this one would need every table around it.
    if op.get_bind().dialect.name != "sqlite":
        op.create_foreign_key(_KEY, _TABLE, "files", ["confirmed_file_id"], ["id"], ondelete="SET NULL")
    op.create_index(_INDEX, _TABLE, ["confirmed_file_id"])


def downgrade() -> None:
    """Remove the columns."""
    if "confirm_by" not in _columns():
        return
    op.drop_index(_INDEX, table_name=_TABLE)
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint(_KEY, _TABLE, type_="foreignkey")
    with op.batch_alter_table(_TABLE) as batch:
        for name in ("confirmed_file_id", "confirmed_at", "confirm_reminded", "confirm_by"):
            batch.drop_column(name)
