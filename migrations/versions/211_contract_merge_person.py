"""Contracts: a merge that can be undone, and whose contract it is when the person says so."""

import sqlalchemy as sa
from alembic import op

revision = "211_contract_merge_person"
down_revision = "210_storage_copies"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("merged_into_id", sa.Integer()),
    ("merge_undo", sa.Text()),
    ("person_key", sa.String(255)),
)


def upgrade() -> None:
    """Add the columns, empty."""
    present = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("contracts")}
    if {name for name, _kind in _COLUMNS} <= present:
        return
    with op.batch_alter_table("contracts") as table:
        for name, kind in _COLUMNS:
            if name not in present:
                table.add_column(sa.Column(name, kind, nullable=True))
        if "merged_into_id" not in present:
            table.create_foreign_key(
                "fk_contracts_merged_into", "contracts", ["merged_into_id"], ["id"], ondelete="SET NULL"
            )
            table.create_index("ix_contracts_merged_into_id", ["merged_into_id"])


def downgrade() -> None:
    """Drop the columns. Merged contracts stay hidden: their letters are in the contract they went into."""
    op.execute("UPDATE contracts SET status = 'replaced' WHERE status = 'merged'")
    with op.batch_alter_table("contracts") as table:
        table.drop_index("ix_contracts_merged_into_id")
        table.drop_constraint("fk_contracts_merged_into", type_="foreignkey")
        for name, _kind in reversed(_COLUMNS):
            table.drop_column(name)
