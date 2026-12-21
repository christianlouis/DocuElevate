"""Switch off Evernote destinations: Evernote is no longer supported (#1566)."""

import sqlalchemy as sa
from alembic import op

revision = "106_retire_evernote"
down_revision = "105_carveout_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Set every Evernote destination inactive. Rows and credentials stay, so nothing is lost."""
    inspector = sa.inspect(op.get_bind())
    if "user_integrations" not in inspector.get_table_names():
        return
    op.execute(
        sa.text("UPDATE user_integrations SET is_active = :off WHERE integration_type = 'EVERNOTE'").bindparams(
            off=False
        )
    )


def downgrade() -> None:
    """Nothing to undo: the old code would only need the rows switched on again by hand."""
