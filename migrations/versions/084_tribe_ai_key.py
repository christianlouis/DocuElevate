"""AI key per Tribe (#1431)."""

import sqlalchemy as sa
from alembic import op

revision = "084_tribe_ai_key"
down_revision = "083_file_ai_source_lock"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tribe_settings") as batch:
        batch.add_column(sa.Column("ai_key_provider", sa.String(20), nullable=True))
        batch.add_column(sa.Column("ai_key_model", sa.String(200), nullable=True))
        batch.add_column(sa.Column("ai_key_encrypted", sa.Text(), nullable=True))
        batch.add_column(sa.Column("ai_key_set_by", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("tribe_settings") as batch:
        batch.drop_column("ai_key_set_by")
        batch.drop_column("ai_key_encrypted")
        batch.drop_column("ai_key_model")
        batch.drop_column("ai_key_provider")
