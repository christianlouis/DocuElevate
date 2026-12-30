"""Lines a person corrected in the recognized text (#2088)."""

import sqlalchemy as sa
from alembic import op

revision = "206_text_corrections"
down_revision = "205_mail_stamps"
branch_labels = None
depends_on = None

_COLUMNS = (("text_corrections", sa.Text()), ("text_corrections_by", sa.String(255)))


def upgrade() -> None:
    """Add the columns, empty."""
    present = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("files")}
    for name, kind in _COLUMNS:
        if name not in present:
            op.add_column("files", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    """Drop the columns."""
    with op.batch_alter_table("files") as table:
        for name, _kind in reversed(_COLUMNS):
            table.drop_column(name)
