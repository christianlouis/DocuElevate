"""Offline lite-to-full database copy. Only the two explicit connections carry data."""

import os
from collections.abc import Callable
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.pool import NullPool

from app.utils.i18n import translate

_BATCH_SIZE = 200
_VERSION = "alembic_version"


class CopyError(Exception):
    """A safe, user-facing explanation of why the copy stopped."""


def _urls(source_url: str, target_url: str, dry_run: bool) -> tuple[URL, URL]:
    source, target = make_url(source_url), make_url(target_url)
    if source.get_backend_name() != "sqlite" or not source.database or not Path(source.database).is_file():
        raise CopyError(translate("cli.copy_source_invalid"))
    path = Path(source.database).resolve()
    # SQLite would otherwise silently create an empty file for a mistyped path.
    source = URL.create("sqlite", database=path.as_uri(), query={"uri": "true", "mode": "ro"})
    if target.drivername == "postgresql":
        target = target.set(drivername="postgresql+psycopg")
    elif target.get_backend_name() == "sqlite":
        if not target.database or target.database == ":memory:" or "uri" in target.query:
            raise CopyError(translate("cli.copy_target_invalid"))
        destination = Path(target.database)
        if destination.exists() and path.samefile(destination):
            raise CopyError(translate("cli.copy_target_invalid"))
        if dry_run and not destination.exists():
            target = URL.create("sqlite")
    elif target.get_backend_name() != "postgresql":
        raise CopyError(translate("cli.copy_target_invalid"))
    return source, target


def _check_source(source: Connection, config: Config, tables: list[sa.Table]) -> None:
    """Reject outdated or incomplete sources before any target changes, even with --force."""
    inspector = sa.inspect(source)
    names = set(inspector.get_table_names())
    if _VERSION in names:
        revision = source.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
        if revision != ScriptDirectory.from_config(config).get_current_head():
            raise CopyError(translate("cli.copy_schema"))
    if names - {_VERSION} != {table.name for table in tables} or any(
        {col["name"] for col in inspector.get_columns(table.name)} != set(table.c.keys()) for table in tables
    ):
        raise CopyError(translate("cli.copy_schema"))
    # SQLite can accept dangling references that PostgreSQL will reject.
    if source.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
        raise CopyError(translate("cli.copy_broken_link"))


def _upgrade_target(target: Connection, config: Config, tracked: bool) -> None:
    from app.database import Base, _create_alembic_version_table, _ensure_alembic_version_capacity

    config.attributes["connection"] = target
    if tracked:
        _ensure_alembic_version_capacity(target)
    else:
        # As in init_db(), revision 001 already expects files and other baseline tables.
        Base.metadata.create_all(target)
        _create_alembic_version_table(target)
        command.stamp(config, "head")
    command.upgrade(config, "head")


def _copy_table(source: Connection, target: Connection, table: sa.Table) -> None:
    # A duplicate or reply can point to a later batch. Restore these nullable links
    # in a second, narrow pass without disabling constraints or buffering the table.
    links = [fk.parent for fk in table.foreign_keys if fk.column.table is table]
    with source.execute(sa.select(table)) as rows:
        for batch in rows.mappings().partitions(_BATCH_SIZE):
            data = [dict(row) for row in batch]
            for link in links:
                for row in data:
                    row[link.name] = None
            target.execute(table.insert(), data)

    for link in links:
        query = sa.select(table.c.id.label("row_id"), link.label("ref_id")).where(link.is_not(None))
        # Suppress onupdate defaults such as document_comments.updated_at.
        values = {column: column for column in table.c if column.onupdate is not None}
        values[link] = sa.bindparam("ref_id")
        update = table.update().where(table.c.id == sa.bindparam("row_id")).values(values)
        with source.execute(query) as rows:
            for batch in rows.mappings().partitions(_BATCH_SIZE):
                target.execute(update, [dict(row) for row in batch])


def _reset_sequences(source: Connection, target: Connection, tables: list[sa.Table]) -> None:
    # AUTOINCREMENT tables (e.g. pdf_passwords) must never reuse even a deleted ID.
    high_water = {}
    if sa.inspect(source).has_table("sqlite_sequence"):
        high_water = dict(source.exec_driver_sql("SELECT name, seq FROM sqlite_sequence").tuples().all())
    for table in tables:
        column = table.autoincrement_column
        if column is None:
            continue
        sequence, maximum = target.execute(
            sa.select(sa.func.pg_get_serial_sequence(table.name, column.name), sa.func.max(column))
        ).one()
        if sequence:
            # PostgreSQL returns a quoted, schema-qualified identifier. RESTART is
            # transactional, so a failed --force copy also restores the original counters.
            next_id = max(0, maximum or 0, high_water.get(table.name, 0)) + 1
            target.execute(
                sa.DDL(
                    "ALTER SEQUENCE %(sequence)s RESTART WITH %(value)d",
                    context={"sequence": sequence, "value": next_id},
                )
            )


def _count(connection: Connection, table: sa.Table) -> int:
    return int(connection.execute(sa.select(sa.func.count()).select_from(table)).scalar_one())


def copy_database(
    source_url: str,
    target_url: str,
    *,
    force: bool,
    dry_run: bool,
    report: Callable[[dict[str, tuple[int, int]]], None],
) -> None:
    """Copy all application tables in a single target transaction, preserving ciphertext and IDs."""
    src, dst = _urls(source_url, target_url, dry_run)
    # Importing the models requires a configured default engine even for offline commands.
    os.environ.setdefault("DATABASE_URL", "sqlite://")
    from app.models import Base

    tables = Base.metadata.sorted_tables
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    with sa.create_engine(src, poolclass=NullPool, hide_parameters=True).connect() as source:
        source.exec_driver_sql("BEGIN")
        _check_source(source, config, tables)

        with sa.create_engine(dst, poolclass=NullPool, hide_parameters=True).begin() as target:
            if target.dialect.name == "sqlite":
                target.exec_driver_sql("PRAGMA foreign_keys=ON")
                target.exec_driver_sql("BEGIN")
            else:
                # SQLite timestamps are naive UTC, regardless of the server's time zone.
                target.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
            existing = set(sa.inspect(target).get_table_names())
            if not force and any(
                target.scalar(sa.select(1).select_from(sa.table(name)).limit(1)) for name in existing - {_VERSION}
            ):
                raise CopyError(translate("cli.copy_populated"))
            if not dry_run:
                _upgrade_target(target, config, _VERSION in existing)
                if force:
                    for table in reversed(tables):
                        target.execute(table.delete())
                for table in tables:
                    _copy_table(source, target, table)

            counts = {
                table.name: (
                    _count(source, table),
                    _count(target, table) if not dry_run or table.name in existing else 0,
                )
                for table in tables
            }
            if not dry_run and any(before != after for before, after in counts.values()):
                report(counts)
                raise CopyError(translate("cli.copy_mismatch"))
            if not dry_run and target.dialect.name == "postgresql":
                _reset_sequences(source, target, tables)
    report(counts)
