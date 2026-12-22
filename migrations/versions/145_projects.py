"""Projects with marks and documents; the properties of the context profile become projects (#1564)."""

import json

import sqlalchemy as sa
from alembic import op

revision = "145_projects"
down_revision = "143_restore_time_defaults"
branch_labels = None
depends_on = None


def _now() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def _move_properties() -> None:
    """Copy the properties of every context profile into projects. The old column keeps its values."""
    bind = op.get_bind()
    profiles = sa.table("user_context_profiles", sa.column("owner_id", sa.String), sa.column("objects", sa.Text))
    projects = sa.table(
        "projects",
        sa.column("owner_id", sa.String),
        sa.column("name", sa.String),
        sa.column("kind", sa.String),
        sa.column("address", sa.String),
    )
    for owner_id, raw in bind.execute(sa.select(profiles.c.owner_id, profiles.c.objects)).fetchall():
        try:
            items = json.loads(raw or "[]")
        except ValueError:
            continue
        for item in items if isinstance(items, list) else []:
            name = " ".join(str(item.get("name") or "").split())[:120] if isinstance(item, dict) else ""
            if not name:
                continue
            kind = item.get("kind") if item.get("kind") in ("rental", "own_use") else "rental"
            address = " ".join(str(item.get("address") or "").split())[:300] or None
            bind.execute(projects.insert().values(owner_id=owner_id, name=name, kind=kind, address=address))


def upgrade() -> None:
    """Create projects, project_identifiers and project_documents."""
    tables = sa.inspect(op.get_bind()).get_table_names()
    if "projects" not in tables:
        op.create_table(
            "projects",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("owner_id", sa.String(length=255), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("kind", sa.String(length=12), nullable=False, server_default="other"),
            sa.Column("address", sa.String(length=300), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=12), nullable=False, server_default="active"),
            sa.Column("source", sa.String(length=12), nullable=False, server_default="user"),
            sa.Column("suggestion_key", sa.String(length=200), nullable=True),
            _now(),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("owner_id", "suggestion_key", name="uq_projects_owner_suggestion"),
        )
        for column in ("id", "owner_id", "status"):
            op.create_index(f"ix_projects_{column}", "projects", [column])
        if "user_context_profiles" in tables:
            _move_properties()
    if "project_identifiers" not in tables:
        op.create_table(
            "project_identifiers",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("kind", sa.String(length=10), nullable=False),
            sa.Column("value", sa.String(length=200), nullable=False),
            sa.Column("value_key", sa.String(length=200), nullable=False),
            sa.Column("source", sa.String(length=12), nullable=False, server_default="user"),
            sa.Column("confirmed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("rejected", sa.Integer(), nullable=False, server_default="0"),
            _now(),
            sa.UniqueConstraint("project_id", "kind", "value_key", name="uq_project_identifiers_value"),
        )
        for column in ("id", "project_id", "value_key"):
            op.create_index(f"ix_project_identifiers_{column}", "project_identifiers", [column])
    if "project_documents" not in tables:
        op.create_table(
            "project_documents",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("file_id", sa.Integer(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
            sa.Column("status", sa.String(length=12), nullable=False, server_default="suggested"),
            sa.Column("source", sa.String(length=12), nullable=False, server_default="rule"),
            sa.Column("reason", sa.Text(), nullable=True),
            _now(),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("project_id", "file_id", name="uq_project_documents_project_file"),
        )
        for column in ("id", "project_id", "file_id", "status"):
            op.create_index(f"ix_project_documents_{column}", "project_documents", [column])


def downgrade() -> None:
    """Drop the project tables. The context profile still holds its earlier properties."""
    for table in ("project_documents", "project_identifiers", "projects"):
        op.drop_table(table)
