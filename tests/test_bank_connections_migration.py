"""Migration 138 (#1633): the tables match the models, existing accounts survive, and it can be undone."""

import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models import BankConnection, BankLine

NEW_COLUMNS = {"bank_connection_id", "lines_fetched_until"}
# Added by migrations 141, 142, 149 and 174.
LATER_COLUMNS = {
    "counterparty_key",
    "no_receipt_needed",
    "provider",
    "pin_encrypted",
    "offers_statements",
    "consent_until",
    "payment_kind",
}


def _load_migration():
    path = Path(__file__).parents[1] / "migrations" / "versions" / "138_bank_connections.py"
    spec = importlib.util.spec_from_file_location("bank_connections_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
def test_upgrade_and_downgrade(tmp_path):
    # Set MIGRATION_TEST_URL to an empty PostgreSQL database to run the same check there.
    engine = sa.create_engine(os.environ.get("MIGRATION_TEST_URL") or f"sqlite:///{tmp_path / 'm.db'}")
    migration = _load_migration()
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("CREATE TABLE financial_accounts (id INTEGER PRIMARY KEY, owner_id VARCHAR)"))
        connection.execute(sa.text("INSERT INTO financial_accounts VALUES (1, 'alice')"))
        migration.op = Operations(MigrationContext.configure(connection))

        migration.upgrade()
        migration.upgrade()  # a second run changes nothing
        inspector = sa.inspect(connection)
        for model in (BankConnection, BankLine):
            columns = {c["name"]: c["nullable"] for c in inspector.get_columns(model.__tablename__)}
            assert columns == {c.name: c.nullable for c in model.__table__.columns if c.name not in LATER_COLUMNS}
            indexes = {i["name"] for i in inspector.get_indexes(model.__tablename__) if i["name"]}
            assert {i.name for i in model.__table__.indexes} <= indexes
        assert NEW_COLUMNS <= {c["name"] for c in inspector.get_columns("financial_accounts")}

        migration.downgrade()
        inspector = sa.inspect(connection)
        assert not {"bank_connections", "bank_lines"} & set(inspector.get_table_names())
        assert not NEW_COLUMNS & {c["name"] for c in inspector.get_columns("financial_accounts")}
        assert connection.execute(sa.text("SELECT owner_id FROM financial_accounts")).scalar() == "alice"
    engine.dispose()
