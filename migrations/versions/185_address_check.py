"""A person can switch off that Google checks the address of a letter."""

import sqlalchemy as sa
from alembic import op

revision = "185_address_check"
down_revision = "184_address_book"
branch_labels = None
depends_on = None

_TABLE, _COLUMN = "user_profiles", "address_check_enabled"


def _there() -> bool:
    return _COLUMN in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the switch. It is on, but nothing is checked before the operator enters a key."""
    if not _there():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    """Remove the switch."""
    if _there():
        with op.batch_alter_table(_TABLE) as table:
            table.drop_column(_COLUMN)
