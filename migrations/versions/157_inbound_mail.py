"""Own mail addresses for documents and the mails that arrive there (#1557)."""

import sqlalchemy as sa
from alembic import op

revision = "157_inbound_mail"
down_revision = "152_merge_digest_and_subscriptions"
branch_labels = None
depends_on = None


def _timestamp(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=nullable)


def _index(table: str, *columns: str, unique: bool = False) -> None:
    for column in columns:
        op.create_index(f"ix_{table}_{column}", table, [column], unique=unique)


def upgrade() -> None:
    """Create the four tables; existing ones are left alone."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "inbound_addresses" not in tables:
        op.create_table(
            "inbound_addresses",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(length=255), nullable=False),
            sa.Column("tribe_id", sa.String(length=64), sa.ForeignKey("tribes.id", ondelete="CASCADE")),
            sa.Column("integration_id", sa.Integer(), sa.ForeignKey("user_integrations.id", ondelete="SET NULL")),
            sa.Column("name", sa.String(length=40), nullable=False),
            sa.Column("secret_part", sa.String(length=16)),
            sa.Column("local_part", sa.String(length=64), nullable=False),
            sa.Column("allowed_senders", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("hold_unknown", sa.Boolean(), nullable=False, server_default=sa.true()),
            _timestamp("created_at"),
            _timestamp("updated_at"),
        )
        _index("inbound_addresses", "owner_id", "tribe_id")
        _index("inbound_addresses", "local_part", unique=True)
    if "retired_inbound_names" not in tables:
        op.create_table(
            "retired_inbound_names",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("local_part_hash", sa.String(length=64), nullable=False),
            sa.Column("holder_hash", sa.String(length=64), nullable=False),
            _timestamp("created_at"),
        )
        _index("retired_inbound_names", "local_part_hash", unique=True)
    if "inbound_mails" not in tables:
        op.create_table(
            "inbound_mails",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("address_id", sa.Integer(), sa.ForeignKey("inbound_addresses.id", ondelete="SET NULL")),
            sa.Column("owner_id", sa.String(length=255), nullable=False),
            sa.Column("provider", sa.String(length=20), nullable=False),
            sa.Column("message_key", sa.String(length=64), nullable=False),
            sa.Column("sender", sa.String(length=320), nullable=False, server_default=""),
            sa.Column("subject", sa.String(length=255), nullable=False, server_default=""),
            sa.Column("raw_path", sa.Text()),
            sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("state", sa.String(length=16), nullable=False, server_default="queued"),
            sa.Column("hold_reason", sa.String(length=20)),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error", sa.String(length=255)),
            sa.Column("attention_item_id", sa.Integer()),
            _timestamp("received_at", nullable=False),
            _timestamp("updated_at", nullable=False),
            sa.UniqueConstraint("address_id", "message_key", name="uq_inbound_mail_message"),
        )
        _index("inbound_mails", "address_id", "owner_id", "state")
    if "inbound_mail_files" not in tables:
        op.create_table(
            "inbound_mail_files",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("mail_id", sa.Integer(), sa.ForeignKey("inbound_mails.id", ondelete="CASCADE"), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.UniqueConstraint("mail_id", "file_id", name="uq_inbound_mail_file"),
        )
        _index("inbound_mail_files", "mail_id", "file_id")


def downgrade() -> None:
    """Drop the tables; the stored mails in WORKDIR/inbound-mail stay on disk."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    for table in ("inbound_mail_files", "inbound_mails", "retired_inbound_names", "inbound_addresses"):
        if table in tables:
            op.drop_table(table)
