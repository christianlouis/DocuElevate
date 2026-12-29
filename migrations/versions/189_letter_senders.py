"""Several senders for own letters."""

import sqlalchemy as sa
from alembic import op

revision = "189_letter_senders"
down_revision = "188_letter_fonts"
branch_labels = None
depends_on = None

_TABLE = "letter_senders"


def _text(name: str, length: int) -> sa.Column:
    return sa.Column(name, sa.String(length), nullable=False, server_default="")


def upgrade() -> None:
    """Create the table and take over the own addresses, which stay where they are for a way back."""
    connection = op.get_bind()
    if _TABLE in sa.inspect(connection).get_table_names():
        return
    table = op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        _text("label", 40),
        _text("name", 80),
        _text("extra", 80),
        _text("street", 80),
        _text("zip", 12),
        _text("city", 80),
        _text("phone", 40),
        _text("email", 80),
        _text("closing", 80),
        _text("under_name", 80),
        sa.Column("signature", sa.String(10), nullable=False, server_default="none"),
        sa.Column("look", sa.Text(), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_letter_senders_owner_id", _TABLE, ["owner_id"])
    names = ("owner_id", "name", "extra", "street", "zip", "city")
    old = sa.table("letter_addresses", *[sa.column(name) for name in (*names, "party_key")])
    own = sa.select(*[old.c[name] for name in names], sa.true()).where(old.c.party_key == "")
    connection.execute(table.insert().from_select([*names, "is_default"], own))


def downgrade() -> None:
    """Remove the senders. The own addresses from before are still in the address book."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table(_TABLE)
