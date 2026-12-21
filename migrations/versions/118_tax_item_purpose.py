"""Tax entry purpose, object, share and reason (#1581); ``source`` may be ``agent``."""

import sqlalchemy as sa
from alembic import op

revision = "118_tax_item_purpose"
down_revision = "115_binder_exports"
branch_labels = None
depends_on = None

TABLE = "tax_items"
NEW = (
    ("purpose", sa.String(length=12), {"nullable": True}),
    ("project_label", sa.String(length=120), {"nullable": True}),
    ("share_percent", sa.Integer(), {"nullable": False, "server_default": "100"}),
    ("reason", sa.String(length=300), {"nullable": True}),
    ("travel_kind", sa.String(length=20), {"nullable": True}),
)


def upgrade() -> None:
    """Add the columns and widen ``source`` so it can hold ``agent``.

    SQLite does not enforce VARCHAR lengths, so the type change only runs elsewhere; that also avoids a table
    rebuild on SQLite.
    """
    bind = op.get_bind()
    existing = {c["name"] for c in sa.inspect(bind).get_columns(TABLE)}
    for name, kind, options in NEW:
        if name not in existing:
            op.add_column(TABLE, sa.Column(name, kind, **options))
    if bind.dialect.name != "sqlite":
        op.alter_column(
            TABLE, "source", type_=sa.String(length=8), existing_type=sa.String(length=4), existing_nullable=False
        )


def downgrade() -> None:
    """Drop the columns; agent items become ``ai`` so ``source`` fits four characters again."""
    op.execute(sa.text("UPDATE tax_items SET source = 'ai' WHERE source = 'agent'"))
    bind = op.get_bind()
    existing = {c["name"] for c in sa.inspect(bind).get_columns(TABLE)}
    if bind.dialect.name != "sqlite":
        op.alter_column(
            TABLE, "source", type_=sa.String(length=4), existing_type=sa.String(length=8), existing_nullable=False
        )
    with op.batch_alter_table(TABLE) as batch:
        for name, _kind, _options in reversed(NEW):
            if name in existing:
                batch.drop_column(name)
