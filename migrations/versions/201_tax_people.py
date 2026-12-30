"""Tax returns of people without an account, and whose return a property belongs to."""

import sqlalchemy as sa
from alembic import op

revision = "201_tax_people"
down_revision = "200_version_stamps"
branch_labels = None
depends_on = None

_PEOPLE = "tax_people"


def upgrade() -> None:
    """Add the table and the column. Existing properties stay in the owner's own return."""
    inspector = sa.inspect(op.get_bind())
    if _PEOPLE not in inspector.get_table_names():
        op.create_table(
            _PEOPLE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(255), nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("names", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_tax_people_owner_id", _PEOPLE, ["owner_id"])
    if "tax_person_id" not in {column["name"] for column in inspector.get_columns("projects")}:
        with op.batch_alter_table("projects") as batch:
            batch.add_column(sa.Column("tax_person_id", sa.Integer(), nullable=True))
            batch.create_foreign_key("fk_projects_tax_person", _PEOPLE, ["tax_person_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    """Drop the column and the table."""
    with op.batch_alter_table("projects") as batch:
        batch.drop_constraint("fk_projects_tax_person", type_="foreignkey")
        batch.drop_column("tax_person_id")
    op.drop_table(_PEOPLE)
