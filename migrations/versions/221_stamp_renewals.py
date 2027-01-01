"""One new time stamp for many old ones, and when each of them runs out (#2108)."""

import sqlalchemy as sa
from alembic import op

revision = "221_stamp_renewals"
down_revision = "217_sent_files"
branch_labels = None
depends_on = None

_STAMPS = ("arrival_stamps", "version_stamps", "mail_stamps")


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns(table)} if inspector.has_table(table) else set()


def upgrade() -> None:
    """Add the table and the columns. They stay empty until the daily job has read the existing stamps."""
    if not sa.inspect(op.get_bind()).has_table("stamp_renewals"):
        op.create_table(
            "stamp_renewals",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("token", sa.LargeBinary(), nullable=False),
            sa.Column("stamped_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("authority", sa.String(255), nullable=False),
            sa.Column("issuer_state", sa.String(12), nullable=False),
            sa.Column("covered", sa.Integer(), nullable=False),
            sa.Column("lists", sa.LargeBinary(), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("renewal_id", sa.Integer(), sa.ForeignKey("stamp_renewals.id"), nullable=True),
            sa.Column("renewal_way", sa.LargeBinary(), nullable=True),
        )
        op.create_index("ix_stamp_renewals_issuer_state", "stamp_renewals", ["issuer_state"])
    for table in _STAMPS:
        columns = _columns(table)
        if not columns or "renewal_id" in columns:
            continue
        with op.batch_alter_table(table, reflect_kwargs={"resolve_fks": False}) as batch:
            batch.add_column(sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
            batch.add_column(sa.Column("renewal_id", sa.Integer(), nullable=True))
            batch.add_column(sa.Column("renewal_way", sa.LargeBinary(), nullable=True))
            batch.create_foreign_key(f"fk_{table}_renewal_id", "stamp_renewals", ["renewal_id"], ["id"])


def downgrade() -> None:
    """Remove the renewals. The stamps themselves stay."""
    for table in _STAMPS:
        if "renewal_id" in _columns(table):
            with op.batch_alter_table(table, reflect_kwargs={"resolve_fks": False}) as batch:
                batch.drop_constraint(f"fk_{table}_renewal_id", type_="foreignkey")
                for name in ("renewal_way", "renewal_id", "expires_at"):
                    batch.drop_column(name)
    if sa.inspect(op.get_bind()).has_table("stamp_renewals"):
        op.drop_table("stamp_renewals")
