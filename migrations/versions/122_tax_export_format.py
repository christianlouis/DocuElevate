"""Tax export format and month (#1622): ``datev`` exports one month or year in the DATEV XML interface online."""

import sqlalchemy as sa
from alembic import op

revision = "122_tax_export_format"
down_revision = "121_attention_items"
branch_labels = None
depends_on = None

TABLE = "tax_exports"
NEW = (
    ("export_format", sa.String(length=12), {"nullable": False, "server_default": "folder"}),
    ("month", sa.Integer(), {"nullable": True}),
)


def upgrade() -> None:
    """Add the columns; existing exports are folder exports."""
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    for name, kind, options in NEW:
        if name not in existing:
            op.add_column(TABLE, sa.Column(name, kind, **options))


def downgrade() -> None:
    """Drop DATEV exports (they live 24 hours anyway), then the columns."""
    op.execute(sa.text("DELETE FROM tax_exports WHERE export_format <> 'folder'"))
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    with op.batch_alter_table(TABLE) as batch:
        for name, _kind, _options in reversed(NEW):
            if name in existing:
                batch.drop_column(name)
