"""Dates without a letter, the terms of a contract, and the answers on the guided pages (#2139, #2140)."""

import sqlalchemy as sa
from alembic import op

revision = "212_own_dates"
down_revision = "211_contract_merge_person"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("term_months", sa.Integer()),
    ("notice_count", sa.Integer()),
    ("notice_unit", sa.String(8)),
    ("renewal_months", sa.Integer()),
    ("withdraw_until", sa.Date()),
)


def upgrade() -> None:
    """Add the tables and the columns, empty."""
    inspector = sa.inspect(op.get_bind())
    present = {column["name"] for column in inspector.get_columns("contracts")}
    missing = [(name, kind) for name, kind in _COLUMNS if name not in present]
    if missing:
        with op.batch_alter_table("contracts") as table:
            for name, kind in missing:
                table.add_column(sa.Column(name, kind, nullable=True))
    if not inspector.has_table("guide_states"):
        op.create_table(
            "guide_states",
            sa.Column("owner_id", sa.String(255), primary_key=True),
            sa.Column("content", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if inspector.has_table("own_dates"):
        return
    op.create_table(
        "own_dates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("ref", sa.String(60), nullable=True),
        sa.Column("title", sa.String(200), nullable=False, server_default=""),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="open"),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reminded_for", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("owner_id", "ref", name="uq_own_dates_owner_ref"),
    )
    op.create_index("ix_own_dates_owner_id", "own_dates", ["owner_id"])


def downgrade() -> None:
    """Drop the tables and the columns."""
    op.drop_table("guide_states")
    op.drop_table("own_dates")
    with op.batch_alter_table("contracts") as table:
        for name, _kind in reversed(_COLUMNS):
            table.drop_column(name)
