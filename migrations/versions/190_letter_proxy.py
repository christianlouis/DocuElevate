"""Letters in somebody else's name: whom a sender writes for, and the power of attorney."""

import sqlalchemy as sa
from alembic import op

revision = "190_letter_proxy"
down_revision = "189_letter_senders"
branch_labels = None
depends_on = None

_TABLE = "letter_senders"
_KEY = "fk_letter_senders_proof_file_id"
_INDEX = "ix_letter_senders_proof_file_id"
_COLUMNS = ("on_behalf_of", "manner", "proof_file_id", "proof_until", "proof_reminded")


def _has_columns() -> bool:
    return "proof_file_id" in {one["name"] for one in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the columns."""
    if _has_columns():
        return
    with op.batch_alter_table(_TABLE, table_kwargs={"sqlite_autoincrement": True}) as table:
        table.add_column(sa.Column("on_behalf_of", sa.String(80), nullable=False, server_default=""))
        table.add_column(sa.Column("manner", sa.String(20), nullable=False, server_default="representation"))
        table.add_column(sa.Column("proof_file_id", sa.Integer(), nullable=True))
        table.add_column(sa.Column("proof_until", sa.Date(), nullable=True))
        table.add_column(sa.Column("proof_reminded", sa.Date(), nullable=True))
        table.create_foreign_key(_KEY, "files", ["proof_file_id"], ["id"], ondelete="SET NULL")
        table.create_index(_INDEX, ["proof_file_id"])


def downgrade() -> None:
    """Remove the columns. The documents stay."""
    if not _has_columns():
        return
    with op.batch_alter_table(_TABLE, table_kwargs={"sqlite_autoincrement": True}) as table:
        table.drop_index(_INDEX)
        table.drop_constraint(_KEY, type_="foreignkey")
        for name in _COLUMNS:
            table.drop_column(name)
