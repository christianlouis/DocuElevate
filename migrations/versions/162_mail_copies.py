"""Mail addresses for shops, with a copy to the user's own mailbox (#1634)."""

import sqlalchemy as sa
from alembic import op

revision = "162_mail_copies"
down_revision = "160_tribe_routing_changes"
branch_labels = None
depends_on = None

_COLUMNS = {
    "inbound_addresses": (
        sa.Column("kind", sa.String(length=10), nullable=False, server_default="scanner"),
        sa.Column("copy_to", sa.String(length=320), nullable=True),
        sa.Column("copy_state", sa.String(length=10), nullable=True),
    ),
    "inbound_mails": (sa.Column("copy_result", sa.String(length=10), nullable=True),),
}


def upgrade() -> None:
    """Add the columns and the table. Existing addresses stay as they are."""
    inspector = sa.inspect(op.get_bind())
    for table, columns in _COLUMNS.items():
        existing = {column["name"] for column in inspector.get_columns(table)}
        for column in columns:
            if column.name not in existing:
                op.add_column(table, column.copy())
    if "ix_inbound_addresses_copy_to" not in {index["name"] for index in inspector.get_indexes("inbound_addresses")}:
        op.create_index("ix_inbound_addresses_copy_to", "inbound_addresses", ["copy_to"])
    if "inbound_copy_targets" not in inspector.get_table_names():
        op.create_table(
            "inbound_copy_targets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("email", sa.String(length=320), nullable=False),
            sa.Column("external_id", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("ix_inbound_copy_targets_email", "inbound_copy_targets", ["email"], unique=True)


def downgrade() -> None:
    """Drop them again. Destination addresses at Cloudflare are not touched."""
    op.drop_table("inbound_copy_targets")
    op.drop_index("ix_inbound_addresses_copy_to", table_name="inbound_addresses")
    for table, columns in _COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column in columns:
                batch.drop_column(column.name)
