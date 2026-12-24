"""Letters that a service prints and posts: the access to it, and the letters."""

import sqlalchemy as sa
from alembic import op

revision = "170_letters"
down_revision = "167_outgoing_webhook_calls"
branch_labels = None
depends_on = None

_ACCOUNTS = "letter_accounts"
_LETTERS = "sent_letters"


def upgrade() -> None:
    """Add both tables."""
    existing = sa.inspect(op.get_bind()).get_table_names()
    if _ACCOUNTS not in existing:
        op.create_table(
            _ACCOUNTS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("provider", sa.String(20), nullable=False),
            sa.Column("credentials_encrypted", sa.Text(), nullable=False),
            sa.Column("sender_name", sa.String(80), nullable=False),
            sa.Column("sender_street", sa.String(80), nullable=False),
            sa.Column("sender_zip", sa.String(20), nullable=False),
            sa.Column("sender_city", sa.String(80), nullable=False),
            sa.Column("live", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index(f"ix_{_ACCOUNTS}_id", _ACCOUNTS, ["id"])
        op.create_index(f"ix_{_ACCOUNTS}_owner_id", _ACCOUNTS, ["owner_id"], unique=True)
    if _LETTERS not in existing:
        op.create_table(
            _LETTERS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("title", sa.String(300), nullable=False),
            sa.Column("provider", sa.String(20), nullable=False),
            sa.Column("provider_id", sa.String(40), nullable=True),
            sa.Column("reference", sa.String(40), nullable=False, unique=True),
            sa.Column("status", sa.String(12), server_default="prepared", nullable=False),
            sa.Column("is_test", sa.Boolean(), nullable=False),
            sa.Column("options", sa.Text(), nullable=False),
            sa.Column("pages", sa.Integer(), nullable=False),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("quoted_cents", sa.Integer(), nullable=True),
            sa.Column("charged_cents", sa.Integer(), nullable=True),
            sa.Column("error", sa.String(40), nullable=True),
            sa.Column("tracking_code", sa.String(40), nullable=True),
            sa.Column("tracking_status", sa.String(300), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        )
        for column in ("id", "owner_id", "file_id", "status"):
            op.create_index(f"ix_{_LETTERS}_{column}", _LETTERS, [column])


def downgrade() -> None:
    """Drop both tables."""
    op.drop_table(_LETTERS)
    op.drop_table(_ACCOUNTS)
