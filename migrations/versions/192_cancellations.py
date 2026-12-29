"""Follow a cancellation until it is confirmed."""

import sqlalchemy as sa
from alembic import op

revision = "192_cancellations"
down_revision = "191_letter_texts"
branch_labels = None
depends_on = None

_TABLE = "letter_drafts"
_INDEX = "ix_letter_drafts_confirmed_file_id"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the columns. All of them start empty."""
    if "confirm_by" in _columns():
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.add_column(sa.Column("confirm_by", sa.Date(), nullable=True))
        batch.add_column(sa.Column("confirm_reminded", sa.Date(), nullable=True))
        batch.add_column(sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("confirmed_file_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_letter_drafts_confirmed_file_id", "files", ["confirmed_file_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index(_INDEX, ["confirmed_file_id"])


def downgrade() -> None:
    """Remove the columns."""
    if "confirm_by" not in _columns():
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_index(_INDEX)
        batch.drop_constraint("fk_letter_drafts_confirmed_file_id", type_="foreignkey")
        for name in ("confirmed_file_id", "confirmed_at", "confirm_reminded", "confirm_by"):
            batch.drop_column(name)
