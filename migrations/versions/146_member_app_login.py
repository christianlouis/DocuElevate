"""Remember which Tribe admin created an app sign-in for a member (#1626)."""

import sqlalchemy as sa
from alembic import op

revision = "146_member_app_login"
down_revision = "144_login_identities"
branch_labels = None
depends_on = None

_TABLE = "qr_login_challenges"
_COLUMNS = (("created_by", sa.String()), ("tribe_id", sa.String(64)))


def upgrade() -> None:
    """Add created_by and tribe_id; both stay empty when someone signs in their own phone."""
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for name, kind in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    """Drop both columns."""
    with op.batch_alter_table(_TABLE) as batch:
        for name, _kind in reversed(_COLUMNS):
            batch.drop_column(name)
