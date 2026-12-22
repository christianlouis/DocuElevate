"""Add the protection level of a document and where it came from (#1577)."""

import sqlalchemy as sa
from alembic import op

revision = "134_protection_level"
down_revision = "133_mcp_oauth"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the level and its source to files (NULL means not classified yet) and mark existing full connections."""
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("files")}
    if "protection_level" not in columns:
        op.add_column("files", sa.Column("protection_level", sa.String(length=2), nullable=True))
    if "protection_level_source" not in columns:
        op.add_column("files", sa.Column("protection_level_source", sa.String(length=20), nullable=True))
    if "ix_files_protection_level" not in {index["name"] for index in inspector.get_indexes("files")}:
        op.create_index("ix_files_protection_level", "files", ["protection_level"])
    grant_columns = {column["name"] for column in inspector.get_columns("mcp_oauth_grants")}
    if "reads_unclassified" not in grant_columns:
        op.add_column(
            "mcp_oauth_grants",
            sa.Column("reads_unclassified", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    # These connections were allowed to read every document's contents. They keep that for documents without
    # a level, so that nothing breaks while the existing documents are being classified.
    # Outside the check above, so that an interrupted run is finished by the next one.
    op.execute(
        sa.text("UPDATE mcp_oauth_grants SET reads_unclassified = :yes WHERE scopes LIKE :scope").bindparams(
            sa.bindparam("yes", True, sa.Boolean()), sa.bindparam("scope", '%"read_fulltext"%')
        )
    )


def downgrade() -> None:
    """Drop the columns."""
    with op.batch_alter_table("mcp_oauth_grants") as batch:
        batch.drop_column("reads_unclassified")
    op.drop_index("ix_files_protection_level", table_name="files")
    with op.batch_alter_table("files") as batch:
        batch.drop_column("protection_level_source")
        batch.drop_column("protection_level")
