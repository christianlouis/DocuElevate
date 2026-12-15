"""Link documents cut out of a stack scan to the scan they came from (#1355)."""

import sqlalchemy as sa
from alembic import op

revision = "078_file_split_parent"
down_revision = "077_document_split_proposals"
branch_labels = None
depends_on = None


def _columns() -> set[str] | None:
    inspector = sa.inspect(op.get_bind())
    if "files" not in inspector.get_table_names():
        return None
    return {col["name"] for col in inspector.get_columns("files")}


def upgrade() -> None:
    columns = _columns()
    if columns is None or "split_parent_id" in columns:
        return
    with op.batch_alter_table("files") as batch:
        batch.add_column(sa.Column("split_parent_id", sa.Integer(), nullable=True))
        batch.create_index("ix_files_split_parent_id", ["split_parent_id"])


def downgrade() -> None:
    columns = _columns()
    if columns is None or "split_parent_id" not in columns:
        return
    with op.batch_alter_table("files") as batch:
        batch.drop_index("ix_files_split_parent_id")
        batch.drop_column("split_parent_id")
