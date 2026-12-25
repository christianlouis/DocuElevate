"""Count corrections made before they were always recorded (#1932)."""

import json
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "176_earlier_corrections"
down_revision = "175_fact_reopened"
branch_labels = None
depends_on = None

_FIELDS = {
    "title",
    "document_type",
    "absender",
    "empfaenger",
    "kommunikationsart",
    "date",
    "tags",
    "filename",
    "betrag",
    "bereich",
}
_SINGLE_USER = "__single_user__"

_files = sa.table(
    "files", sa.column("id", sa.Integer), sa.column("owner_id", sa.String), sa.column("ai_metadata", sa.Text)
)
_corrections = sa.table(
    "metadata_corrections",
    sa.column("owner_id", sa.String),
    sa.column("file_id", sa.Integer),
    sa.column("field", sa.String),
    sa.column("ai_value", sa.Text),
    sa.column("user_value", sa.Text),
    sa.column("created_at", sa.DateTime(timezone=True)),
)


def _edited(raw: str) -> tuple[list[str], datetime | None]:
    """Return the corrected fields of one document and when that was."""
    try:
        data = json.loads(raw)
    except ValueError:
        return [], None
    fields = data.get("edited_fields") if isinstance(data, dict) else None
    if not isinstance(fields, list):
        return [], None
    try:
        when = datetime.fromisoformat(str(data.get("edited_at")))
    except ValueError:
        when = None
    return sorted({field for field in fields if isinstance(field, str)} & _FIELDS), when


def upgrade() -> None:
    """Add one row without values per field a person had corrected. The old values are not known any more."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not {"files", "metadata_corrections"} <= set(inspector.get_table_names()):
        return
    if not {"owner_id", "ai_metadata"} <= {column["name"] for column in inspector.get_columns("files")}:
        return  # a database that was only partly created has no corrections either
    known = {tuple(row) for row in bind.execute(sa.select(_corrections.c.file_id, _corrections.c.field))}
    edited = bind.execute(
        sa.select(_files.c.id, _files.c.owner_id, _files.c.ai_metadata).where(
            _files.c.ai_metadata.like('%"edited_fields"%')
        )
    ).all()
    rows = []
    for file_id, owner_id, raw in edited:
        fields, when = _edited(raw)
        rows += [
            {
                "owner_id": owner_id or _SINGLE_USER,
                "file_id": file_id,
                "field": field,
                "created_at": when or sa.func.now(),
            }
            for field in fields
            if (file_id, field) not in known
        ]
    for row in rows:
        bind.execute(_corrections.insert().values(**row))


def downgrade() -> None:
    """Remove the added rows again; every recorded correction has a value from the AI, if only an empty one."""
    op.execute(_corrections.delete().where(_corrections.c.ai_value.is_(None)))
