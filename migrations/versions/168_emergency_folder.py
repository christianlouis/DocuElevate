"""Emergency folder: settings, chosen documents and trusted people (#1543)."""

import sqlalchemy as sa
from alembic import op

revision = "168_emergency_folder"
down_revision = "167_outgoing_webhook_calls"
branch_labels = None
depends_on = None

_TIME = sa.DateTime(timezone=True)


def upgrade() -> None:
    """Add the three tables."""
    existing = sa.inspect(op.get_bind()).get_table_names()
    if "emergency_folders" not in existing:
        op.create_table(
            "emergency_folders",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("wait_days", sa.Integer(), server_default="7", nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("updated_at", _TIME, server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_emergency_folders_id", "emergency_folders", ["id"])
        op.create_index("ix_emergency_folders_owner_id", "emergency_folders", ["owner_id"], unique=True)
    if "emergency_documents" not in existing:
        op.create_table(
            "emergency_documents",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("created_at", _TIME, server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("owner_id", "file_id", name="uq_emergency_documents_owner_file"),
        )
        for column in ("id", "owner_id", "file_id"):
            op.create_index(f"ix_emergency_documents_{column}", "emergency_documents", [column])
    if "emergency_contacts" not in existing:
        op.create_table(
            "emergency_contacts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("email", sa.String(320), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False),
            sa.Column("access_hash", sa.String(64), nullable=True),
            sa.Column("status", sa.String(12), server_default="idle", nullable=False),
            sa.Column("requested_at", _TIME, nullable=True),
            sa.Column("opens_at", _TIME, nullable=True),
            sa.Column("reminded_at", _TIME, nullable=True),
            sa.Column("opened_at", _TIME, nullable=True),
            sa.Column("closes_at", _TIME, nullable=True),
            sa.Column("access_sent_at", _TIME, nullable=True),
            sa.Column("viewed_at", _TIME, nullable=True),
            sa.Column("refused_at", _TIME, nullable=True),
            sa.Column("attention_item_id", sa.Integer(), nullable=True),
            sa.Column("created_at", _TIME, server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("owner_id", "email", name="uq_emergency_contacts_owner_email"),
        )
        for column in ("id", "owner_id", "status"):
            op.create_index(f"ix_emergency_contacts_{column}", "emergency_contacts", [column])
        for column in ("token_hash", "access_hash"):
            op.create_index(f"ix_emergency_contacts_{column}", "emergency_contacts", [column], unique=True)


def downgrade() -> None:
    """Drop the tables."""
    for table in ("emergency_contacts", "emergency_documents", "emergency_folders"):
        op.drop_table(table)
