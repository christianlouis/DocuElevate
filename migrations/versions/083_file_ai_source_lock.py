"""Keep a deleted source's AI block on its files (#1428 follow-up)."""

import sqlalchemy as sa
from alembic import op

revision = "083_file_ai_source_lock"
down_revision = "082_tribe_ai_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("files", sa.Column("ai_source_locked", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("files") as batch:
        batch.drop_column("ai_source_locked")
