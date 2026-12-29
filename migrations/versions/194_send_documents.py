"""Mails with documents, and links made at storage services.

Revision ID: 194_send_documents
Revises: 193_signed_letters
"""

import sqlalchemy as sa
from alembic import op

revision = "194_send_documents"
down_revision = "193_signed_letters"
branch_labels = None
depends_on = None


def _there() -> bool:
    return sa.inspect(op.get_bind()).has_table("storage_links")


def upgrade() -> None:
    """Add the two tables."""
    if _there():
        return
    op.create_table(
        "sent_mails",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("recipients", sa.Text(), nullable=False),
        sa.Column("subject", sa.String(300), nullable=False),
        sa.Column("sender", sa.String(255), nullable=False),
        sa.Column("via_server", sa.Boolean(), nullable=False),
        sa.Column("shared_link_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("error", sa.String(40), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "request_id", name="uq_sent_mails_owner_request"),
    )
    for column in ("id", "owner_id", "file_id", "created_at"):
        op.create_index(f"ix_sent_mails_{column}", "sent_mails", [column])
    op.create_table(
        "storage_links",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_id", sa.String(255), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("integration_id", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("remote", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    )
    for column in ("id", "owner_id", "file_id", "ended_at"):
        op.create_index(f"ix_storage_links_{column}", "storage_links", [column])


def downgrade() -> None:
    """Remove the two tables. Links at the storage services stay until they are ended there."""
    op.drop_table("storage_links")
    op.drop_table("sent_mails")
