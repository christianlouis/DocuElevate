"""Duplicate check: how documents without text look."""

import sqlalchemy as sa
from alembic import op

revision = "219_duplicate_looks"
down_revision = "213_duplicate_check"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table, empty. A background task fills it once the check is switched on."""
    if "duplicate_looks" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "duplicate_looks",
            sa.Column(
                "file_id",
                sa.Integer(),
                sa.ForeignKey("files.id", ondelete="CASCADE"),
                primary_key=True,
                autoincrement=False,
            ),
            sa.Column("coarse", sa.LargeBinary(), nullable=True),
            sa.Column("small", sa.LargeBinary(), nullable=True),
        )


def downgrade() -> None:
    """Drop the table. It is filled again from the documents."""
    op.drop_table("duplicate_looks")
