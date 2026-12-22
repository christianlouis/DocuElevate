#!/usr/bin/env python3
"""Compare a database with the models: missing tables, columns, defaults and NOT NULL.

Read-only. It connects to ``DATABASE_URL`` (or ``--url``) and prints one line per
difference. A database that was moved to another server with a generic tool can lose
defaults and NOT NULL without any visible error (#1747).

Usage::

    python scripts/check_live_schema.py
    python scripts/check_live_schema.py --url sqlite:////data/db/docuelevate.db

Exit code 0: no difference. 1: differences found.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def schema_differences(engine: sa.Engine) -> list[str]:
    """Return what the models declare and the database behind *engine* lacks."""
    import app.models  # noqa: F401  (registers all tables)
    from app.database import Base

    inspector = sa.inspect(engine)
    existing = set(inspector.get_table_names())
    differences: list[str] = []
    for table in sorted(Base.metadata.tables.values(), key=lambda item: item.name):
        if table.name not in existing:
            differences.append(f"{table.name}: table is missing")
            continue
        columns = {column["name"]: column for column in inspector.get_columns(table.name)}
        for column in table.columns:
            live = columns.get(column.name)
            if live is None:
                differences.append(f"{table.name}.{column.name}: column is missing")
                continue
            if column.server_default is not None and live["default"] is None:
                differences.append(f"{table.name}.{column.name}: default is missing")
            if not column.nullable and live["nullable"] and not column.primary_key:
                differences.append(f"{table.name}.{column.name}: NOT NULL is missing")
    return differences


def main() -> int:
    """Print the differences and return the exit code."""
    parser = argparse.ArgumentParser(description="Compare a database with the DocuElevate models (read-only).")
    parser.add_argument("--url", help="SQLAlchemy URL; default is DATABASE_URL")
    url = parser.parse_args().url
    if url is None:
        from app.config import settings

        url = settings.database_url
    engine = sa.create_engine(url)
    try:
        differences = schema_differences(engine)
    finally:
        engine.dispose()
    print("\n".join(differences) if differences else "The database matches the models.")
    return 1 if differences else 0


if __name__ == "__main__":
    sys.exit(main())
