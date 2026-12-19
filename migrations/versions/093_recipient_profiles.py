"""Recipient profiles and the carve-out dry run results (#1143, #1145)."""

import sqlalchemy as sa
from alembic import op

revision = "093_recipient_profiles"
down_revision = "092_separator_sheet_recipients"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add profile and classification tables; nothing is classified yet."""
    op.create_table(
        "recipient_profiles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tribe_id", sa.String(64), sa.ForeignKey("tribes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="person"),
        sa.Column("user_id", sa.String(), nullable=True),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("names", sa.Text(), nullable=True),
        sa.Column("aliases", sa.Text(), nullable=True),
        sa.Column("emails", sa.Text(), nullable=True),
        sa.Column("identifiers", sa.Text(), nullable=True),
        sa.Column("addresses", sa.Text(), nullable=True),
        sa.Column("member_ids", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_recipient_profiles_id", "recipient_profiles", ["id"])
    op.create_index("ix_recipient_profiles_tribe_id", "recipient_profiles", ["tribe_id"])
    op.create_index("ix_recipient_profiles_user_id", "recipient_profiles", ["user_id"])
    op.create_table(
        "recipient_classifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tribe_id", sa.String(64), nullable=False),
        sa.Column("run_by", sa.String(), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("category", sa.String(16), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("recipients", sa.Text(), nullable=True),
        sa.Column("evidence", sa.Text(), nullable=True),
        sa.Column("classifier_version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("file_id", "tribe_id", name="uq_recipient_classifications_file_tribe"),
    )
    op.create_index("ix_recipient_classifications_id", "recipient_classifications", ["id"])
    op.create_index("ix_recipient_classifications_file_id", "recipient_classifications", ["file_id"])
    op.create_index("ix_recipient_classifications_tribe_id", "recipient_classifications", ["tribe_id"])
    op.create_index("ix_recipient_classifications_decision", "recipient_classifications", ["decision"])


def downgrade() -> None:
    """Drop the dry run results and the profiles."""
    op.drop_table("recipient_classifications")
    op.drop_table("recipient_profiles")
