"""Own look of the instance and of each Tribe: logo, name, colours, font (#1442)."""

import sqlalchemy as sa
from alembic import op

revision = "169_branding"
down_revision = "167_outgoing_webhook_calls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create both tables. They stay empty until somebody sets a look, and nothing changes before that."""
    existing = sa.inspect(op.get_bind()).get_table_names()
    if "branding" not in existing:
        op.create_table(
            "branding",
            sa.Column("scope", sa.String(64), primary_key=True),
            sa.Column("tribe_id", sa.String(64), sa.ForeignKey("tribes.id", ondelete="CASCADE"), unique=True),
            sa.Column("product_name", sa.String(40)),
            sa.Column("accent", sa.String(7)),
            sa.Column("neutral", sa.String(7)),
            sa.Column("font", sa.String(30)),
            sa.Column("corners", sa.String(10)),
            sa.Column("footer_text", sa.String(200)),
            sa.Column("support_url", sa.String(500)),
            sa.Column("login_slug", sa.String(40), unique=True),
            sa.Column("logo_id", sa.String(32)),
            sa.Column("logo_dark_id", sa.String(32)),
            sa.Column("icon_id", sa.String(32)),
            sa.Column("font_id", sa.String(32)),
            sa.Column("tribes_allowed", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("tribes_public", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("updated_by", sa.String()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
    if "branding_files" not in existing:
        op.create_table(
            "branding_files",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column(
                "scope", sa.String(64), sa.ForeignKey("branding.scope", ondelete="CASCADE"), nullable=False, index=True
            ),
            sa.Column("kind", sa.String(10), nullable=False),
            sa.Column("content_type", sa.String(50), nullable=False),
            sa.Column("data", sa.LargeBinary(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )


def downgrade() -> None:
    """Drop both tables; the pages show the built-in look again."""
    op.drop_table("branding_files")
    op.drop_table("branding")
