"""Remember the user name of the account a sign-in is connected to."""

import sqlalchemy as sa
from alembic import op

revision = "164_login_identity_username"
down_revision = "160_tribe_routing_changes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column. Sign-ins connected before keep using the account ID as the user name."""
    if "username" in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("login_identities")}:
        return
    op.add_column("login_identities", sa.Column("username", sa.String(255), nullable=True))


def downgrade() -> None:
    """Drop the column."""
    with op.batch_alter_table("login_identities") as batch:
        batch.drop_column("username")
