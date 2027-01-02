"""The number on a paper original and where the paper lies (#1949)."""

import sqlalchemy as sa
from alembic import op

revision = "216_paper_originals"
down_revision = "219_duplicate_looks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add both tables, empty."""
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("paper_series"):
        op.create_table(
            "paper_series",
            sa.Column("series", sa.String(64), primary_key=True),
            sa.Column("last_number", sa.Integer(), nullable=False, server_default="0"),
        )
    if inspector.has_table("paper_originals"):
        return
    op.create_table(
        "paper_originals",
        sa.Column(
            "file_id",
            sa.Integer(),
            sa.ForeignKey("files.id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("series", sa.String(64), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("place", sa.String(200), nullable=False, server_default=""),
        sa.Column("paperless_state", sa.String(8), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("series", "number", name="uq_paper_originals_series_number"),
    )
    op.create_index("ix_paper_originals_number", "paper_originals", ["number"])


def downgrade() -> None:
    """Drop both tables."""
    op.drop_table("paper_originals")
    op.drop_table("paper_series")
