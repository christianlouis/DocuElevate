"""Addresses of other sides are read from letters and can be suggested while typing."""

import sqlalchemy as sa
from alembic import op

revision = "184_address_book"
down_revision = "183_letter_delivery"
branch_labels = None
depends_on = None

_TABLE = "letter_addresses"
_INDEX = "ix_letter_addresses_file_id"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add where an address comes from. Those kept so far were all written by the person."""
    known = _columns()
    with op.batch_alter_table(_TABLE) as table:
        if "source" not in known:
            table.add_column(sa.Column("source", sa.String(10), nullable=False, server_default="person"))
        if "hidden" not in known:
            table.add_column(sa.Column("hidden", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "letter_day" not in known:
            table.add_column(sa.Column("letter_day", sa.Date(), nullable=True))
        if "file_id" not in known:
            table.add_column(sa.Column("file_id", sa.Integer(), nullable=True))
            table.create_foreign_key("fk_letter_addresses_file_id", "files", ["file_id"], ["id"], ondelete="SET NULL")
            table.create_index(_INDEX, ["file_id"])


def downgrade() -> None:
    """Remove what was read from letters, and the columns."""
    if "source" not in _columns():
        return
    op.execute(sa.text("DELETE FROM letter_addresses WHERE source <> 'person' OR hidden"))
    with op.batch_alter_table(_TABLE) as table:
        table.drop_index(_INDEX)
        table.drop_constraint("fk_letter_addresses_file_id", type_="foreignkey")
        for name in ("file_id", "letter_day", "hidden", "source"):
            table.drop_column(name)
