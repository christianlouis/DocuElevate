"""Cover the processing-step lookups for the start page."""

from alembic import op

revision = "087_status_step_file"
down_revision = "086_split_proposal_review"
branch_labels = None
depends_on = None

_INDEX = "ix_file_processing_steps_status_step_file"


def upgrade() -> None:
    """Keep the single-column indexes and add one for the grouped status counts."""
    op.create_index(_INDEX, "file_processing_steps", ["status", "step_name", "file_id"])


def downgrade() -> None:
    """Drop only the composite index."""
    op.drop_index(_INDEX, table_name="file_processing_steps")
