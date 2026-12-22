"""Give every Tribe member a compartment colour of their own."""

from collections import Counter

import sqlalchemy as sa
from alembic import op

revision = "137_tribe_member_color"
down_revision = "136_agent_questions"
branch_labels = None
depends_on = None

# Order at the time of this migration; app/utils/tribe_colors.py may grow later.
_COLORS = ("peach", "sky", "sun", "mint", "lavender", "rose", "leaf", "stone")


def upgrade() -> None:
    """Add tribe_memberships.color and hand out colours in the order people joined."""
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("tribe_memberships")}
    if "color" not in columns:
        op.add_column(
            "tribe_memberships", sa.Column("color", sa.String(length=16), nullable=False, server_default=_COLORS[0])
        )
    table = sa.table(
        "tribe_memberships",
        sa.column("id", sa.Integer),
        sa.column("tribe_id", sa.String),
        sa.column("created_at", sa.DateTime),
        sa.column("color", sa.String),
    )
    rows = bind.execute(sa.select(table.c.id, table.c.tribe_id).order_by(table.c.created_at, table.c.id)).all()
    seen: Counter[str] = Counter()
    for row_id, tribe_id in rows:
        color = _COLORS[seen[tribe_id] % len(_COLORS)]
        seen[tribe_id] += 1
        if color != _COLORS[0]:
            bind.execute(table.update().where(table.c.id == row_id).values(color=color))


def downgrade() -> None:
    """Drop tribe_memberships.color."""
    with op.batch_alter_table("tribe_memberships") as batch:
        batch.drop_column("color")
