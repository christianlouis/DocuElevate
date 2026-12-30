"""Tax suggestions that follow the person's answers."""

import sqlalchemy as sa
from alembic import op

revision = "199_tax_learning"
down_revision = "198_document_versions"
branch_labels = None
depends_on = None

_ITEMS = "tax_items"
_REVIEWS = "tax_reviews"


def _new_columns() -> list[sa.Column]:
    return [
        sa.Column("first_category", sa.String(32), nullable=True),
        sa.Column("advice", sa.String(8), nullable=True),
        sa.Column("advice_out", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("advice_reason", sa.String(300), nullable=True),
    ]


def upgrade() -> None:
    """Add the columns and the table of the AI runs. Existing entries stay as they are."""
    inspector = sa.inspect(op.get_bind())
    existing = {column["name"] for column in inspector.get_columns(_ITEMS)}
    for column in _new_columns():
        if column.name not in existing:
            op.add_column(_ITEMS, column)
    if _REVIEWS in inspector.get_table_names():
        return
    op.create_table(
        _REVIEWS,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=True),
        sa.Column("person_owner_id", sa.String(255), nullable=True),
        sa.Column("tax_year", sa.Integer(), nullable=False),
        sa.Column("answers", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("looked_at", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("changed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_tax_reviews_owner_id", _REVIEWS, ["owner_id"])


def downgrade() -> None:
    """Drop the table and the columns."""
    op.drop_table(_REVIEWS)
    with op.batch_alter_table(_ITEMS) as batch:
        for column in _new_columns():
            batch.drop_column(column.name)
