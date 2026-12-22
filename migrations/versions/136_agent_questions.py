"""Questions of assistants with a key, a name and a free answer (#1563)."""

import sqlalchemy as sa
from alembic import op

revision = "136_agent_questions"
down_revision = "134_protection_level"
branch_labels = None
depends_on = None

_INDEX = "uq_attention_items_owner_agent_key"


def upgrade() -> None:
    """Add who asked, the asker's key for the question and the user's own words to attention_items."""
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("attention_items")}
    for name, length in (("agent_name", 100), ("agent_key", 200), ("answer_text", 1000)):
        if name not in columns:
            op.add_column("attention_items", sa.Column(name, sa.String(length=length), nullable=True))
    if _INDEX not in {index["name"] for index in inspector.get_indexes("attention_items")}:
        op.create_index(_INDEX, "attention_items", ["owner_id", "agent_key"], unique=True)


def downgrade() -> None:
    """Drop the columns."""
    op.drop_index(_INDEX, table_name="attention_items")
    with op.batch_alter_table("attention_items") as batch:
        batch.drop_column("answer_text")
        batch.drop_column("agent_key")
        batch.drop_column("agent_name")
