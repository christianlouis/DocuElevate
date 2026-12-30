"""A Tribe can stop filing letters for somebody else in the storage of the person who scanned them."""

import sqlalchemy as sa
from alembic import op

revision = "202_owner_copies"
down_revision = "200_version_stamps"
branch_labels = None
depends_on = None

_TABLE = "tribe_settings"
_COLUMN = "file_owner_copies"


def _has_column() -> bool:
    return _COLUMN in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    """Add the switch. It is on for every Tribe, which is how it worked before."""
    if not _has_column():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    """Remove the switch."""
    if _has_column():
        op.drop_column(_TABLE, _COLUMN)
