"""Copies of deleted documents at the storage destinations."""

import sqlalchemy as sa
from alembic import op

revision = "182_trashed_copies"
down_revision = "181_keep_whole_scan"
branch_labels = None
depends_on = None

_TABLE = "trashed_copies"


def upgrade() -> None:
    """Create the table. It stays empty until somebody deletes a document everywhere."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("integration_id", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("wanted", sa.String(8), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("reason", sa.String(16), nullable=True),
        sa.Column("undo", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("file_id", "integration_id", name="uq_trashed_copies_file_integration"),
    )
    op.create_index("ix_trashed_copies_file_id", _TABLE, ["file_id"])
    op.create_index("ix_trashed_copies_state", _TABLE, ["state"])


def downgrade() -> None:
    """Drop the table. Copies that were deleted stay deleted."""
    op.drop_table(_TABLE)
