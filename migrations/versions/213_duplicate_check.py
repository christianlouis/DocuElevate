"""Duplicate check: keys to find documents with the same content, and what was found and decided."""

import sqlalchemy as sa
from alembic import op

revision = "213_duplicate_check"
down_revision = "211_contract_merge_person"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create both tables, empty. A background task fills in the keys once the check is switched on."""
    present = set(sa.inspect(op.get_bind()).get_table_names())
    if "duplicate_checks" not in present:
        op.create_table(
            "duplicate_checks",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("other_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("percent", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("details", sa.Text(), nullable=True),
            sa.Column("payload", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("decided_by", sa.String(), nullable=True),
            sa.UniqueConstraint("file_id", name="uq_duplicate_checks_file_id"),
        )
        op.create_index("ix_duplicate_checks_other_id", "duplicate_checks", ["other_id"])
        op.create_index("ix_duplicate_checks_state", "duplicate_checks", ["state"])
    if "duplicate_keys" not in present:
        op.create_table(
            "duplicate_keys",
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("key", sa.BigInteger(), primary_key=True, autoincrement=False),
        )
        op.create_index("ix_duplicate_keys_key_file", "duplicate_keys", ["key", "file_id"])


def downgrade() -> None:
    """Drop both tables. Documents that wait for an answer have to be processed again afterwards."""
    op.drop_table("duplicate_keys")
    op.drop_table("duplicate_checks")
