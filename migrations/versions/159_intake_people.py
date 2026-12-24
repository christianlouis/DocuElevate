"""The people a waiting document of a Tribe's shared intake is for, as far as its text names them (#1431)."""

import sqlalchemy as sa
from alembic import op

revision = "159_intake_people"
down_revision = "158_filing_tribe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column and the table. Existing documents count as not checked yet."""
    inspector = sa.inspect(op.get_bind())
    if "intake_people_state" not in {column["name"] for column in inspector.get_columns("files")}:
        op.add_column("files", sa.Column("intake_people_state", sa.String(16), nullable=True))
    if "intake_people" not in inspector.get_table_names():
        op.create_table(
            "intake_people",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("file_id", "user_id", name="uq_intake_people_file_user"),
        )
        for column in ("id", "file_id", "user_id"):
            op.create_index(f"ix_intake_people_{column}", "intake_people", [column])


def downgrade() -> None:
    """Drop both. Documents keep their recipients and their assignment."""
    op.drop_table("intake_people")
    op.drop_column("files", "intake_people_state")
