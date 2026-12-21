"""Resumable Paperless-ngx archive import (#1708)."""

import sqlalchemy as sa
from alembic import op

revision = "129_paperless_import"
down_revision = "128_sftp_intake"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the job ledger and the per-document dedup table."""
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "paperless_import_jobs" not in tables:
        op.create_table(
            "paperless_import_jobs",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column(
                "integration_id",
                sa.Integer(),
                sa.ForeignKey("user_integrations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("mode", sa.String(length=20), nullable=False, server_default="keep"),
            sa.Column("dry_run", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("state", sa.String(length=20), nullable=False, server_default="queued"),
            sa.Column("next_page", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("total", sa.Integer(), nullable=True),
            sa.Column("imported", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("skipped", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sample", sa.Text(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("ix_paperless_import_jobs_owner_id", "paperless_import_jobs", ["owner_id"])
        op.create_index("ix_paperless_import_jobs_integration_id", "paperless_import_jobs", ["integration_id"])
        op.create_index("ix_paperless_import_jobs_state", "paperless_import_jobs", ["state"])
    if "paperless_import_objects" not in tables:
        op.create_table(
            "paperless_import_objects",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(), nullable=False),
            sa.Column("paperless_host", sa.String(length=255), nullable=False),
            sa.Column("paperless_id", sa.Integer(), nullable=False),
            sa.Column("checksum", sa.String(length=64), nullable=True),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
            sa.Column("imported_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("owner_id", "paperless_host", "paperless_id", name="uq_paperless_import_doc"),
        )
        op.create_index("ix_paperless_import_objects_owner_id", "paperless_import_objects", ["owner_id"])
        op.create_index("ix_paperless_import_objects_checksum", "paperless_import_objects", ["checksum"])


def downgrade() -> None:
    """Drop both tables; documents already imported stay."""
    op.drop_index("ix_paperless_import_objects_checksum", table_name="paperless_import_objects")
    op.drop_index("ix_paperless_import_objects_owner_id", table_name="paperless_import_objects")
    op.drop_table("paperless_import_objects")
    op.drop_index("ix_paperless_import_jobs_state", table_name="paperless_import_jobs")
    op.drop_index("ix_paperless_import_jobs_integration_id", table_name="paperless_import_jobs")
    op.drop_index("ix_paperless_import_jobs_owner_id", table_name="paperless_import_jobs")
    op.drop_table("paperless_import_jobs")
