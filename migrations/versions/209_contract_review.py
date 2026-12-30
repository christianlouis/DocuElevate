"""Contracts found by a look at all letters of a sender: name, category, property, end, and the runs."""

import sqlalchemy as sa
from alembic import op

revision = "209_contract_review"
down_revision = "208_assignment_rules"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("name", sa.String(120)),
    ("category", sa.String(12)),
    ("holder", sa.String(200)),
    ("numbers", sa.Text()),
    ("project_id", sa.Integer()),
    ("ended_on", sa.Date()),
    ("cancelled_on", sa.Date()),
    ("reason", sa.String(300)),
    ("reviewed_at", sa.DateTime(timezone=True)),
    ("decided_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    """Add the columns, empty. A status other than ``suggested`` was set by a person until now."""
    inspector = sa.inspect(op.get_bind())
    present = {column["name"] for column in inspector.get_columns("contracts")}
    if not {name for name, _kind in _COLUMNS} <= present:
        with op.batch_alter_table("contracts") as table:
            for name, kind in _COLUMNS:
                if name not in present:
                    table.add_column(sa.Column(name, kind, nullable=True))
            if "project_id" not in present:
                table.create_foreign_key(
                    "fk_contracts_project", "projects", ["project_id"], ["id"], ondelete="SET NULL"
                )
                table.create_index("ix_contracts_project_id", ["project_id"])
    op.execute("UPDATE contracts SET decided_at = updated_at WHERE status <> 'suggested' AND decided_at IS NULL")
    if "contract_reviews" in inspector.get_table_names():
        return
    op.create_table(
        "contract_reviews",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=True),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("todo", sa.Text(), nullable=True),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("calls_done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("calls_failed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("found", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_file_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_contract_reviews_owner_id", "contract_reviews", ["owner_id"])


def downgrade() -> None:
    """Drop the runs and the columns; earlier suggestions become suggestions again."""
    op.execute("UPDATE contracts SET status = 'suggested' WHERE status = 'replaced'")
    op.drop_table("contract_reviews")
    with op.batch_alter_table("contracts") as table:
        table.drop_index("ix_contracts_project_id")
        table.drop_constraint("fk_contracts_project", type_="foreignkey")
        for name, _kind in reversed(_COLUMNS):
            table.drop_column(name)
