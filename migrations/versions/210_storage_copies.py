"""The question whether existing documents are copied to a storage destination, and the run that copies them."""

import sqlalchemy as sa
from alembic import op

revision = "210_storage_copies"
down_revision = "209_contract_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table, empty: destinations from before are not asked about."""
    if "storage_copies" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "storage_copies",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column(
            "integration_id",
            sa.Integer(),
            sa.ForeignKey("user_integrations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("max_file_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("integration_id", name="uq_storage_copies_integration"),
    )
    op.create_index("ix_storage_copies_owner_id", "storage_copies", ["owner_id"])


def downgrade() -> None:
    """Drop the table. Copies that were made stay where they are."""
    op.drop_table("storage_copies")
