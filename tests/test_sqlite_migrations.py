"""Upgrades on SQLite (#1613) and restored time defaults (#1747)."""

import importlib.util
import os
import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import Session

from app.database import Base, _create_alembic_version_table, _run_alembic_upgrade
from app.models import AuditLog
from app.utils.audit_service import record_event
from app.utils.db_migrate import migrate_data
from scripts.check_live_schema import schema_differences

ROOT = Path(__file__).parents[1]

# The tables that existed before Alembic was introduced. Revision 001 builds on them.
BASELINE = """
CREATE TABLE documents (id INTEGER PRIMARY KEY, filename VARCHAR, sender VARCHAR, recipient VARCHAR, tags VARCHAR,
    summary VARCHAR);
CREATE UNIQUE INDEX ix_documents_filename ON documents (filename);
CREATE TABLE files (id INTEGER NOT NULL PRIMARY KEY, filehash VARCHAR NOT NULL, original_filename VARCHAR,
    local_filename VARCHAR NOT NULL, file_size INTEGER NOT NULL, mime_type VARCHAR,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE UNIQUE INDEX ix_files_filehash ON files (filehash);
CREATE TABLE processing_logs (id INTEGER NOT NULL PRIMARY KEY, file_id INTEGER REFERENCES files (id), task_id VARCHAR,
    step_name VARCHAR, status VARCHAR, message VARCHAR, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE application_settings (id INTEGER NOT NULL PRIMARY KEY, key VARCHAR NOT NULL, value VARCHAR,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE UNIQUE INDEX ix_application_settings_key ON application_settings (key);
INSERT INTO files (id, filehash, local_filename, file_size) VALUES (1, 'abc', '/workdir/a.pdf', 10);
"""
LITE_ROWS = """
INSERT INTO files (id, filehash, local_filename, file_size, is_duplicate, legal_hold)
    VALUES (1, 'abc', '/workdir/a.pdf', 10, 0, 0);
INSERT INTO audit_logs (id, user, action) VALUES (1, 'alice', 'login');
"""


def _database(path: Path, sql: str, revision: str | None = None) -> sa.Engine:
    """Create a SQLite file from *sql*, tracked by Alembic and stamped at *revision*."""
    with sqlite3.connect(path) as raw:
        raw.executescript(sql)
    raw.close()
    engine = sa.create_engine(f"sqlite:///{path}")
    with engine.begin() as connection:
        _create_alembic_version_table(connection)
        if revision:
            config = Config()
            config.set_main_option("script_location", str(ROOT / "migrations"))
            config.attributes["connection"] = connection
            command.stamp(config, revision)
    return engine


def _load_migration():
    path = ROOT / "migrations" / "versions" / "141_restore_time_defaults.py"
    spec = importlib.util.spec_from_file_location("restore_time_defaults", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.integration
class TestSqliteUpgrade:
    """The same upgrade that a lite container runs at start."""

    def test_from_the_first_revision(self, tmp_path):
        engine = _database(tmp_path / "base.db", BASELINE)
        _run_alembic_upgrade(engine)
        assert schema_differences(engine) == []
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT local_filename FROM files")) == "/workdir/a.pdf"
        engine.dispose()

    def test_from_the_first_lite_release(self, tmp_path):
        """Lite did not exist three months ago, so its first release is the oldest real installation."""
        schema = (ROOT / "tests" / "fixtures" / "lite_schema_102.sql").read_text(encoding="utf-8")
        engine = _database(tmp_path / "lite.db", schema + LITE_ROWS, "102_demo_accounts")
        _run_alembic_upgrade(engine)
        assert schema_differences(engine) == []
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT filehash FROM files")) == "abc"
            assert connection.scalar(sa.text("SELECT action FROM audit_logs")) == "login"
        engine.dispose()


@pytest.mark.integration
class TestTimeDefaults:
    def test_frozen_list_matches_the_models(self):
        """A typo in the list would silently skip a column. Later columns bring their own default."""
        frozen = {(table, column) for table, columns in _load_migration().TIME_COLUMNS.items() for column in columns}
        declared = {(c.table.name, c.name) for table in Base.metadata.tables.values() for c in table.columns}
        assert frozen <= declared

    def test_migration_restores_lost_defaults(self, tmp_path):
        """MIGRATION_TEST_URL (an empty PostgreSQL database) runs the same check there."""
        engine = sa.create_engine(os.environ.get("MIGRATION_TEST_URL") or f"sqlite:///{tmp_path / 'm.db'}")
        insert = sa.text("INSERT INTO audit_logs (id, \"user\", action) VALUES (:id, 'alice', 'login')")
        migration = _load_migration()
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    'CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, timestamp TIMESTAMP, "user" VARCHAR NOT NULL, '
                    "action VARCHAR NOT NULL, severity VARCHAR(16))"
                )
            )
            connection.execute(insert, {"id": 1})
            migration.op = Operations(MigrationContext.configure(connection))
            migration.upgrade()
            migration.upgrade()  # a second run changes nothing
            connection.execute(insert, {"id": 2})

            rows = connection.execute(sa.text("SELECT timestamp, severity FROM audit_logs ORDER BY id")).all()
            assert rows[0] == (None, None)  # the lost time is not invented
            assert rows[1].timestamp is not None
            assert rows[1].severity == "info"
            assert "settings_audit_log" in sa.inspect(connection).get_table_names()
        engine.dispose()

    def test_record_event_does_not_need_the_default(self, tmp_path):
        engine = sa.create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, timestamp DATETIME, user VARCHAR, action VARCHAR, "
                    "resource_type VARCHAR, resource_id VARCHAR, ip_address VARCHAR, details TEXT, severity VARCHAR)"
                )
            )
        with Session(engine) as db:
            entry_id = record_event(db, action="login", user="alice").id
            db.expire_all()
            assert db.get(AuditLog, entry_id).timestamp is not None
        engine.dispose()

    def test_data_migration_keeps_the_defaults(self, tmp_path):
        source, target = (f"sqlite:///{tmp_path / name}" for name in ("source.db", "target.db"))
        engine = sa.create_engine(source)
        Base.metadata.create_all(engine)
        engine.dispose()
        assert migrate_data(source, target)["success"]
        engine = sa.create_engine(target)
        assert schema_differences(engine) == []
        engine.dispose()
