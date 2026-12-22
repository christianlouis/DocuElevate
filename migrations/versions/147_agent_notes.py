"""Notes that DocuElevate keeps up to date in a destination (#1775)."""

import sqlalchemy as sa
from alembic import op

revision = "147_agent_notes"
down_revision = "141_bank_imports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create agent_notes."""
    if "agent_notes" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "agent_notes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "integration_id", sa.Integer(), sa.ForeignKey("user_integrations.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("note_key", sa.String(length=80), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("ai_text", sa.Text(), nullable=True),
        sa.Column("ai_hash", sa.String(length=64), nullable=True),
        sa.Column("ai_model", sa.String(length=120), nullable=True),
        sa.Column("ai_sources", sa.Text(), nullable=True),
        sa.Column("ai_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("written_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("integration_id", "note_key", name="uq_agent_notes_integration_key"),
    )
    for column in ("id", "integration_id"):
        op.create_index(f"ix_agent_notes_{column}", "agent_notes", [column])


def downgrade() -> None:
    """Drop agent_notes. The delivered files stay where they are."""
    op.drop_table("agent_notes")
