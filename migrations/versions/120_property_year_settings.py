"""Property year file (#1621): expected documents per property and "not applicable" marks per year."""

import sqlalchemy as sa
from alembic import op

revision = "120_property_year_settings"
down_revision = "118_tax_item_purpose"
branch_labels = None
depends_on = None

TABLE = "property_year_settings"


def upgrade() -> None:
    """Create the table unless it exists."""
    if TABLE in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("property_code", sa.String(length=12), nullable=False),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("expected", sa.Text(), nullable=True),
        sa.Column("not_applicable", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.UniqueConstraint("owner_id", "property_code", "year", name="uq_property_year_setting"),
    )
    op.create_index("ix_property_year_settings_id", TABLE, ["id"])
    op.create_index("ix_property_year_settings_owner_id", TABLE, ["owner_id"])


def downgrade() -> None:
    """Drop the table again."""
    if TABLE not in sa.inspect(op.get_bind()).get_table_names():
        return
    op.drop_index("ix_property_year_settings_owner_id", table_name=TABLE)
    op.drop_index("ix_property_year_settings_id", table_name=TABLE)
    op.drop_table(TABLE)
