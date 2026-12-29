"""Time stamps of new originals."""

import sqlalchemy as sa
from alembic import op

revision = "195_arrival_stamps"
down_revision = "193_signed_letters"
branch_labels = None
depends_on = None

_TABLE = "arrival_stamps"


def upgrade() -> None:
    """Create the table. It stays empty until ARRIVAL_STAMP_ENABLED is set."""
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_path", sa.String(1024), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("token", sa.LargeBinary(), nullable=False),
        sa.Column("stamped_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("authority", sa.String(255), nullable=False),
        sa.Column("issuer_state", sa.String(12), nullable=False),
        sa.UniqueConstraint("file_id", "source_path", name="uq_arrival_stamps_file_source"),
    )
    op.create_index("ix_arrival_stamps_issuer_state", _TABLE, ["issuer_state"])


def downgrade() -> None:
    """Drop the table."""
    op.drop_table(_TABLE)
