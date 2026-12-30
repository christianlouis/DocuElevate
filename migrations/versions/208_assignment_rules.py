"""Rules in the person's own words that say whom letters are about, and which letters they caught."""

import sqlalchemy as sa
from alembic import op

revision = "208_assignment_rules"
down_revision = "206_text_corrections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the tables, empty."""
    present = sa.inspect(op.get_bind()).get_table_names()
    if "assignment_rules" not in present:
        op.create_table(
            "assignment_rules",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("sentence", sa.Text(), nullable=False),
            sa.Column("conditions", sa.Text(), nullable=False),
            sa.Column("action", sa.String(8), nullable=False),
            sa.Column("target", sa.String(300), nullable=False),
            sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_assignment_rules_owner_id", "assignment_rules", ["owner_id"])
    if "assignment_hits" not in present:
        op.create_table(
            "assignment_hits",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("rule_id", sa.Integer(), sa.ForeignKey("assignment_rules.id", ondelete="CASCADE"), nullable=True),
            sa.Column("action", sa.String(8), nullable=False),
            sa.Column("target", sa.String(300), nullable=False),
            sa.Column("status", sa.String(8), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("rule_id", "file_id", name="uq_assignment_hits_rule_file"),
        )
        for column in ("owner_id", "file_id", "rule_id"):
            op.create_index(f"ix_assignment_hits_{column}", "assignment_hits", [column])


def downgrade() -> None:
    """Drop the tables."""
    op.drop_table("assignment_hits")
    op.drop_table("assignment_rules")
