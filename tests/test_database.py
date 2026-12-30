"""Tests for app/database.py module."""

import warnings
from unittest.mock import MagicMock, patch

import pytest

from app.database import get_db, init_db


@pytest.mark.unit
class TestInitDb:
    """Tests for init_db function."""

    def test_init_db_creates_tables(self):
        """Test that init_db creates tables without error."""
        # In test environment, DATABASE_URL is sqlite:///:memory:
        init_db()

    @patch("app.database.make_url")
    @patch("app.database.Base")
    def test_init_db_with_sqlite_file(self, mock_base, mock_make_url, tmp_path):
        """Test init_db with a file-based SQLite database."""
        db_path = str(tmp_path / "test_db" / "test.db")
        mock_url = MagicMock()
        mock_url.get_backend_name.return_value = "sqlite"
        mock_url.database = db_path
        mock_make_url.return_value = mock_url

        init_db()

    @patch("app.database.make_url")
    @patch("app.database.Base")
    def test_init_db_with_memory_db(self, mock_base, mock_make_url):
        """Test init_db with in-memory database."""
        mock_url = MagicMock()
        mock_url.get_backend_name.return_value = "sqlite"
        mock_url.database = ":memory:"
        mock_make_url.return_value = mock_url

        init_db()

    @patch("app.database.make_url")
    @patch("app.database.Base")
    def test_init_db_with_non_sqlite(self, mock_base, mock_make_url):
        """Test init_db with non-SQLite database."""
        mock_url = MagicMock()
        mock_url.get_backend_name.return_value = "postgresql"
        mock_make_url.return_value = mock_url

        init_db()

    def test_init_db_skips_create_all_for_tracked_database(self, tmp_path):
        """Regression test: init_db must not call create_all for Alembic-tracked databases.

        When a database already has alembic_version tracking (e.g. at migration 008),
        calling Base.metadata.create_all() before Alembic migrations would create tables
        that are also created by pending migrations (e.g. webhook_configs in migration 009),
        causing OperationalError: table webhook_configs already exists.
        """
        from sqlalchemy import create_engine, text
        from sqlalchemy import inspect as sa_inspect

        db_path = str(tmp_path / "regression_tracked.db")
        test_engine = create_engine(f"sqlite:///{db_path}")

        # Set up a database at migration 008 state (webhook_configs does not yet exist)
        with test_engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, filehash VARCHAR NOT NULL, "
                    "original_filename VARCHAR, local_filename VARCHAR NOT NULL, "
                    "original_file_path VARCHAR, processed_file_path VARCHAR, "
                    "file_size INTEGER NOT NULL, mime_type VARCHAR, "
                    "is_duplicate BOOLEAN DEFAULT 0 NOT NULL, duplicate_of_id INTEGER, "
                    "ocr_text TEXT, ai_metadata TEXT, document_title VARCHAR, "
                    "ocr_quality_score INTEGER, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE processing_logs ("
                    "id INTEGER PRIMARY KEY, file_id INTEGER, task_id VARCHAR, "
                    "step_name VARCHAR, status VARCHAR, message VARCHAR, detail TEXT, "
                    "timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE file_processing_steps ("
                    "id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, "
                    "step_name VARCHAR NOT NULL, status VARCHAR NOT NULL, "
                    "started_at DATETIME, completed_at DATETIME, error_message TEXT, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE saved_searches ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR NOT NULL, "
                    "name VARCHAR NOT NULL, filters TEXT NOT NULL, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "UNIQUE (user_id, name))"
                )
            )
            conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            conn.execute(text("INSERT INTO alembic_version VALUES ('008_add_performance_indexes')"))

        # Patch the module-level engine and DB_URL so init_db uses our test database
        with patch("app.database.engine", test_engine), patch("app.database.DB_URL", f"sqlite:///{db_path}"):
            # Must NOT raise OperationalError: table webhook_configs already exists
            init_db()

        inspector = sa_inspect(test_engine)
        table_names = inspector.get_table_names()
        # webhook_configs created by Alembic migration 009 (not by create_all)
        assert "webhook_configs" in table_names
        # embedding column added by Alembic migration 010
        files_columns = {col["name"] for col in inspector.get_columns("files")}
        assert "embedding" in files_columns

        test_engine.dispose()

    def test_init_db_creates_shared_links_for_database_missing_table(self, tmp_path):
        """Regression test: databases at revision 026 that skipped 025_add_shared_links.

        Migration 025_add_shared_links was inserted into the chain between
        024_add_api_tokens and 025_add_user_notifications after some databases
        had already been migrated past that point.  Migration 027 creates the
        table idempotently so those databases are repaired.
        """
        from sqlalchemy import create_engine, text
        from sqlalchemy import inspect as sa_inspect

        db_path = str(tmp_path / "regression_shared_links.db")
        test_engine = create_engine(f"sqlite:///{db_path}")

        # Set up a database at revision 026 but WITHOUT the shared_links table.
        # This simulates a DB that was migrated before 025_add_shared_links
        # was inserted into the chain.
        with test_engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, filehash VARCHAR NOT NULL, "
                    "original_filename VARCHAR, local_filename VARCHAR NOT NULL, "
                    "original_file_path VARCHAR, processed_file_path VARCHAR, "
                    "file_size INTEGER NOT NULL, mime_type VARCHAR, "
                    "is_duplicate BOOLEAN DEFAULT 0 NOT NULL, duplicate_of_id INTEGER, "
                    "ocr_text TEXT, ai_metadata TEXT, document_title VARCHAR, "
                    "ocr_quality_score INTEGER, created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE processing_logs ("
                    "id INTEGER PRIMARY KEY, file_id INTEGER, task_id VARCHAR, "
                    "step_name VARCHAR, status VARCHAR, message VARCHAR, detail TEXT, "
                    "timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE file_processing_steps ("
                    "id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, "
                    "step_name VARCHAR NOT NULL, status VARCHAR NOT NULL, "
                    "started_at DATETIME, completed_at DATETIME, error_message TEXT, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE saved_searches ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id VARCHAR NOT NULL, "
                    "name VARCHAR NOT NULL, filters TEXT NOT NULL, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "UNIQUE (user_id, name))"
                )
            )
            # user_imap_accounts was created by migration 022 and must exist
            # before migration 032 (ALTER TABLE ... ADD COLUMN) can run.
            conn.execute(
                text(
                    "CREATE TABLE user_imap_accounts ("
                    "id INTEGER PRIMARY KEY, owner_id VARCHAR NOT NULL, "
                    "name VARCHAR(255) NOT NULL, host VARCHAR(255) NOT NULL, "
                    "port INTEGER NOT NULL DEFAULT 993, username VARCHAR(255) NOT NULL, "
                    "password VARCHAR(1024) NOT NULL, use_ssl BOOLEAN NOT NULL DEFAULT 1, "
                    "delete_after_process BOOLEAN NOT NULL DEFAULT 0, "
                    "is_active BOOLEAN NOT NULL DEFAULT 1, "
                    "last_checked_at DATETIME, last_error TEXT, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            # backup_records was created by migration 021 and must exist
            # before migration 063 adds actionable failure details.
            conn.execute(
                text(
                    "CREATE TABLE backup_records ("
                    "id INTEGER PRIMARY KEY, filename VARCHAR(255) NOT NULL UNIQUE, "
                    "local_path VARCHAR(1024), backup_type VARCHAR(20) NOT NULL, "
                    "size_bytes INTEGER NOT NULL DEFAULT 0, checksum VARCHAR(64), "
                    "status VARCHAR(20) NOT NULL DEFAULT 'ok', "
                    "remote_destination VARCHAR(50), remote_path VARCHAR(1024), "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            # local_users was introduced before revision 026 and is required
            # by the later signup-consent migration in the chain.
            conn.execute(
                text(
                    "CREATE TABLE local_users ("
                    "id INTEGER PRIMARY KEY, email VARCHAR(255) NOT NULL UNIQUE, "
                    "username VARCHAR(64) NOT NULL UNIQUE, display_name VARCHAR(255), "
                    "hashed_password VARCHAR(255) NOT NULL, is_active BOOLEAN NOT NULL DEFAULT 0, "
                    "is_admin BOOLEAN NOT NULL DEFAULT 0, email_verification_token VARCHAR(128), "
                    "email_verification_sent_at DATETIME, password_reset_token VARCHAR(128), "
                    "password_reset_sent_at DATETIME, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            # user_profiles predates revision 026 and is altered by the
            # signup-consent migration near the head of the chain.
            conn.execute(text("CREATE TABLE user_profiles (id INTEGER PRIMARY KEY, user_id VARCHAR(255) NOT NULL)"))
            conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            conn.execute(text("INSERT INTO alembic_version VALUES ('026_add_scheduled_jobs')"))

        with patch("app.database.engine", test_engine), patch("app.database.DB_URL", f"sqlite:///{db_path}"):
            init_db()

        inspector = sa_inspect(test_engine)
        table_names = inspector.get_table_names()
        assert "shared_links" in table_names

        # Verify the shared_links table has the expected columns.
        columns = {col["name"] for col in inspector.get_columns("shared_links")}
        assert "id" in columns
        assert "token" in columns
        assert "file_id" in columns
        assert "owner_id" in columns
        assert "expires_at" in columns
        assert "is_active" in columns

        backup_columns = {col["name"] for col in inspector.get_columns("backup_records")}
        assert "error_detail" in backup_columns

        test_engine.dispose()


@pytest.mark.unit
class TestGetDb:
    """Tests for get_db function."""

    def test_get_db_yields_session(self):
        """Test that get_db yields a session and closes it."""
        gen = get_db()
        session = next(gen)
        assert session is not None
        # Clean up
        try:
            next(gen)
        except StopIteration:
            pass

    def test_get_db_closes_session_on_exit(self):
        """Test that the session is closed when exiting the generator."""
        gen = get_db()
        session = next(gen)
        # Force the generator to close
        gen.close()


@pytest.mark.unit
class TestSchemaMigrations:
    """Tests for schema migration logic."""

    def test_processing_log_detail_column_exists(self, db_session):
        """Test that ProcessingLog has the detail column."""
        from app.models import ProcessingLog

        log = ProcessingLog(
            task_id="test-task",
            step_name="test_step",
            status="success",
            message="Short message",
            detail="Verbose worker log output\nWith multiple lines",
        )
        db_session.add(log)
        db_session.commit()
        db_session.refresh(log)

        assert log.detail == "Verbose worker log output\nWith multiple lines"

    def test_processing_log_detail_nullable(self, db_session):
        """Test that detail column is nullable (backward compatible)."""
        from app.models import ProcessingLog

        log = ProcessingLog(
            task_id="test-task-2",
            step_name="test_step",
            status="success",
            message="Short message",
        )
        db_session.add(log)
        db_session.commit()
        db_session.refresh(log)

        assert log.detail is None

    def test_deprecated_run_schema_migrations_warns(self, tmp_path):
        """Test that _run_schema_migrations emits a DeprecationWarning."""
        from sqlalchemy import create_engine

        from app.database import _run_schema_migrations

        db_path = str(tmp_path / "deprecation_test.db")
        engine = create_engine(f"sqlite:///{db_path}")

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            _run_schema_migrations(engine)

            assert len(w) == 1
            assert issubclass(w[0].category, DeprecationWarning)
            assert "deprecated" in str(w[0].message).lower()
            assert "Alembic" in str(w[0].message)

        engine.dispose()

    def test_deprecated_migration_still_adds_detail_column(self, tmp_path):
        """Test that deprecated _run_schema_migrations still works for legacy callers."""
        from sqlalchemy import create_engine, text

        from app.database import _run_schema_migrations

        # Create a database with the old schema (no detail column)
        db_path = str(tmp_path / "migration_test.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE processing_logs ("
                    "id INTEGER PRIMARY KEY, "
                    "file_id INTEGER, "
                    "task_id VARCHAR, "
                    "step_name VARCHAR, "
                    "status VARCHAR, "
                    "message VARCHAR, "
                    "timestamp DATETIME)"
                )
            )

        # Run deprecated migrations (suppress warning for test clarity)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        # Verify detail column was added
        from sqlalchemy import inspect

        inspector = inspect(engine)
        columns = [col["name"] for col in inspector.get_columns("processing_logs")]
        assert "detail" in columns

        engine.dispose()

    def test_deprecated_migration_adds_file_path_columns(self, tmp_path):
        """Test that deprecated _run_schema_migrations adds file path columns to files table."""
        from sqlalchemy import create_engine, text

        from app.database import _run_schema_migrations

        # Create a database with the old schema (no file path columns)
        db_path = str(tmp_path / "migration_files_test.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filename VARCHAR, "
                    "filehash VARCHAR, "
                    "upload_date DATETIME)"
                )
            )

        # Run deprecated migrations
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        # Verify columns were added with correct types
        from sqlalchemy import inspect

        inspector = inspect(engine)
        columns = {col["name"]: col for col in inspector.get_columns("files")}

        assert "original_file_path" in columns
        assert columns["original_file_path"]["type"].__class__.__name__ in ("VARCHAR", "String", "TEXT")

        assert "processed_file_path" in columns
        assert columns["processed_file_path"]["type"].__class__.__name__ in ("VARCHAR", "String", "TEXT")

        assert "is_duplicate" in columns
        assert columns["is_duplicate"]["type"].__class__.__name__ in ("BOOLEAN", "Integer")

        assert "duplicate_of_id" in columns
        assert columns["duplicate_of_id"]["type"].__class__.__name__ in ("INTEGER", "Integer")

        assert "ocr_text" in columns
        assert "ai_metadata" in columns
        assert "document_title" in columns

        engine.dispose()

    def test_deprecated_migration_handles_missing_tables_gracefully(self, tmp_path):
        """Test that deprecated migrations don't fail when tables don't exist."""
        from sqlalchemy import create_engine

        from app.database import _run_schema_migrations

        # Create an empty database
        db_path = str(tmp_path / "empty_db_test.db")
        engine = create_engine(f"sqlite:///{db_path}")

        # Run migrations - should not raise any errors
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        engine.dispose()

    def test_deprecated_migration_is_idempotent(self, tmp_path):
        """Test that running deprecated migrations multiple times is safe."""
        from sqlalchemy import create_engine, text

        from app.database import _run_schema_migrations

        # Create a database with old schema
        db_path = str(tmp_path / "idempotent_test.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE processing_logs ("
                    "id INTEGER PRIMARY KEY, "
                    "file_id INTEGER, "
                    "task_id VARCHAR, "
                    "step_name VARCHAR, "
                    "status VARCHAR, "
                    "message VARCHAR, "
                    "timestamp DATETIME)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filename VARCHAR, "
                    "filehash VARCHAR, "
                    "upload_date DATETIME)"
                )
            )

        # Run deprecated migrations multiple times
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)
            _run_schema_migrations(engine)
            _run_schema_migrations(engine)

        # Verify all columns exist and no errors occurred
        from sqlalchemy import inspect

        inspector = inspect(engine)

        processing_log_columns = [col["name"] for col in inspector.get_columns("processing_logs")]
        assert "detail" in processing_log_columns

        files_columns = [col["name"] for col in inspector.get_columns("files")]
        assert "original_file_path" in files_columns
        assert "processed_file_path" in files_columns
        assert "is_duplicate" in files_columns
        assert "duplicate_of_id" in files_columns
        assert "ocr_text" in files_columns
        assert "ai_metadata" in files_columns
        assert "document_title" in files_columns

        engine.dispose()


@pytest.mark.unit
class TestInitDbErrors:
    """Tests for error handling in init_db function."""

    @patch("app.database._run_alembic_upgrade")
    @patch("app.database.make_url")
    def test_init_db_handles_sqlalchemy_error(self, mock_make_url, mock_alembic_upgrade):
        """Test that init_db properly handles SQLAlchemy errors."""
        from sqlalchemy import exc

        mock_url = MagicMock()
        mock_url.get_backend_name.return_value = "sqlite"
        mock_url.database = ":memory:"
        mock_make_url.return_value = mock_url

        # Simulate a SQLAlchemy error during the Alembic upgrade step, which is
        # always executed regardless of whether alembic_version already exists.
        mock_alembic_upgrade.side_effect = exc.SQLAlchemyError("Database error")

        with pytest.raises(exc.SQLAlchemyError):
            init_db()


@pytest.mark.unit
class TestMultiVersionMigrations:
    """Test deprecated migration scenarios from various database versions.

    These tests verify the deprecated _run_schema_migrations function still
    works for legacy callers. New schema changes should use Alembic exclusively.
    """

    def test_migration_from_v1_to_v2_processing_logs(self, tmp_path):
        """Test migration from v1 (no detail column) to v2 (with detail)."""
        from sqlalchemy import create_engine, inspect, text

        from app.database import _run_schema_migrations

        # Create v1 database (without detail column)
        db_path = str(tmp_path / "v1_to_v2.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE processing_logs ("
                    "id INTEGER PRIMARY KEY, "
                    "file_id INTEGER, "
                    "task_id VARCHAR, "
                    "step_name VARCHAR, "
                    "status VARCHAR, "
                    "message VARCHAR, "
                    "timestamp DATETIME)"
                )
            )
            # Insert test data
            conn.execute(
                text(
                    "INSERT INTO processing_logs (task_id, step_name, status, message) "
                    "VALUES ('test-1', 'test_step', 'success', 'Test message')"
                )
            )

        # Run migration to v2
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        # Verify detail column exists and old data is preserved
        inspector = inspect(engine)
        columns = [col["name"] for col in inspector.get_columns("processing_logs")]
        assert "detail" in columns

        # Verify old data still accessible
        with engine.connect() as conn:
            result = conn.execute(text("SELECT task_id, message, detail FROM processing_logs WHERE task_id = 'test-1'"))
            row = result.fetchone()
            assert row[0] == "test-1"
            assert row[1] == "Test message"
            assert row[2] is None  # detail should be NULL for old records

        engine.dispose()

    def test_migration_from_v1_to_v3_files_table(self, tmp_path):
        """Test migration from v1 (basic) to v3 (with dedup columns)."""
        from sqlalchemy import create_engine, inspect, text

        from app.database import _run_schema_migrations

        # Create v1 database (minimal files table)
        db_path = str(tmp_path / "v1_to_v3.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filename VARCHAR, "
                    "filehash VARCHAR, "
                    "upload_date DATETIME)"
                )
            )
            # Insert test data
            conn.execute(text("INSERT INTO files (filename, filehash) VALUES ('test.pdf', 'abc123')"))

        # Run migration to v3 (adds path columns and dedup columns)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        # Verify all new columns exist
        inspector = inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("files")}
        assert "original_file_path" in columns
        assert "processed_file_path" in columns
        assert "is_duplicate" in columns
        assert "duplicate_of_id" in columns

        # Verify old data preserved with default values
        with engine.connect() as conn:
            result = conn.execute(text("SELECT filename, is_duplicate FROM files WHERE filename = 'test.pdf'"))
            row = result.fetchone()
            assert row[0] == "test.pdf"
            # is_duplicate should be False (0) by default
            assert row[1] in (0, False)

        engine.dispose()

    def test_migration_with_unique_index_already_dropped(self, tmp_path):
        """Test that migration handles case where unique index was already dropped."""
        from sqlalchemy import create_engine, text

        from app.database import _run_schema_migrations

        # Create database without unique index
        db_path = str(tmp_path / "no_index.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filename VARCHAR, "
                    "filehash VARCHAR, "
                    "original_file_path VARCHAR, "
                    "processed_file_path VARCHAR, "
                    "is_duplicate BOOLEAN DEFAULT FALSE NOT NULL, "
                    "duplicate_of_id INTEGER)"
                )
            )

        # Run migration - should not error even though there's no index to drop
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        # Should complete without error
        engine.dispose()

    def test_migration_partial_state(self, tmp_path):
        """Test migration from partial state (some columns added, some missing)."""
        from sqlalchemy import create_engine, inspect, text

        from app.database import _run_schema_migrations

        # Create database with only some of the new columns
        db_path = str(tmp_path / "partial.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            # Files table with only original_file_path, missing processed_file_path and dedup columns
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filename VARCHAR, "
                    "filehash VARCHAR, "
                    "original_file_path VARCHAR)"
                )
            )
            # Processing logs with detail column already present
            conn.execute(
                text(
                    "CREATE TABLE processing_logs ("
                    "id INTEGER PRIMARY KEY, "
                    "task_id VARCHAR, "
                    "step_name VARCHAR, "
                    "status VARCHAR, "
                    "message VARCHAR, "
                    "detail TEXT, "
                    "timestamp DATETIME)"
                )
            )

        # Run migration - should add missing columns only
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        # Verify all columns exist now
        inspector = inspect(engine)
        files_columns = {col["name"] for col in inspector.get_columns("files")}
        assert "original_file_path" in files_columns
        assert "processed_file_path" in files_columns
        assert "is_duplicate" in files_columns
        assert "duplicate_of_id" in files_columns

        logs_columns = {col["name"] for col in inspector.get_columns("processing_logs")}
        assert "detail" in logs_columns

        engine.dispose()

    def test_migration_drops_unique_index_with_quoted_name(self, tmp_path):
        """Test that a unique filehash index whose name requires quoting is dropped correctly.

        Index names containing special characters such as dashes must be quoted by
        the dialect's identifier_preparer before being interpolated into raw SQL.
        This test verifies that _run_schema_migrations() handles such names without
        SQL errors and leaves the underlying table and its data intact.
        """
        from sqlalchemy import create_engine, inspect, text

        from app.database import _run_schema_migrations

        db_path = str(tmp_path / "quoted_index.db")
        engine = create_engine(f"sqlite:///{db_path}")

        # Build a files table that contains all columns the migration expects,
        # then add a unique index on filehash whose name contains a dash — a
        # character that requires quoting by the dialect's identifier_preparer.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filename VARCHAR, "
                    "filehash VARCHAR, "
                    "original_file_path VARCHAR, "
                    "processed_file_path VARCHAR, "
                    "is_duplicate BOOLEAN DEFAULT FALSE NOT NULL, "
                    "duplicate_of_id INTEGER)"
                )
            )
            # Index name deliberately contains a dash to exercise the quoting path.
            conn.execute(text('CREATE UNIQUE INDEX "ix-filehash-unique" ON files (filehash)'))
            conn.execute(text("INSERT INTO files (filename, filehash) VALUES ('doc.pdf', 'abc123')"))

        # Confirm the index exists before migration.
        inspector = inspect(engine)
        pre_indexes = [idx["name"] for idx in inspector.get_indexes("files")]
        assert "ix-filehash-unique" in pre_indexes

        # Run migration — must not raise despite the special character in the index name.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            _run_schema_migrations(engine)

        # The unique index on filehash must have been dropped.
        inspector = inspect(engine)
        post_indexes = inspector.get_indexes("files")
        remaining_unique_filehash = [
            idx for idx in post_indexes if idx.get("unique") and "filehash" in idx.get("column_names", [])
        ]
        assert remaining_unique_filehash == [], (
            f"Expected unique filehash index to be dropped, but found: {remaining_unique_filehash}"
        )

        # The table and its data must still be intact.
        files_columns = {col["name"] for col in inspector.get_columns("files")}
        assert "id" in files_columns
        assert "filename" in files_columns
        assert "filehash" in files_columns

        with engine.connect() as conn:
            row = conn.execute(text("SELECT filename, filehash FROM files WHERE filehash = 'abc123'")).fetchone()
        assert row is not None
        assert row[0] == "doc.pdf"
        assert row[1] == "abc123"

        engine.dispose()

    def test_migration_exception_handling(self, tmp_path):
        """Test that migration handles exceptions gracefully for index operations."""
        from sqlalchemy import create_engine, text

        from app.database import _run_schema_migrations

        # Create database with all columns but trigger exception path
        db_path = str(tmp_path / "exception_test.db")
        engine = create_engine(f"sqlite:///{db_path}")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filename VARCHAR, "
                    "filehash VARCHAR, "
                    "original_file_path VARCHAR, "
                    "processed_file_path VARCHAR, "
                    "is_duplicate BOOLEAN DEFAULT FALSE NOT NULL, "
                    "duplicate_of_id INTEGER)"
                )
            )

        # Run migration - should handle the exception path for index operations
        # (when get_indexes might have issues)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                _run_schema_migrations(engine)
            # Should complete without raising
        except Exception as e:
            pytest.fail(f"Migration should handle exceptions gracefully: {e}")

        engine.dispose()


@pytest.mark.unit
class TestAlembicUpgrade:
    """Tests for Alembic-based migration management."""

    def test_widens_legacy_postgresql_version_column(self):
        """Long revision IDs fit databases created with Alembic's legacy VARCHAR(32)."""
        from sqlalchemy import String

        from app.database import _ensure_alembic_version_capacity

        connection = MagicMock()
        connection.dialect.name = "postgresql"
        inspector = MagicMock()
        inspector.get_columns.return_value = [{"name": "version_num", "type": String(32)}]

        with patch("sqlalchemy.inspect", return_value=inspector):
            _ensure_alembic_version_capacity(connection)

        statement = str(connection.execute.call_args.args[0])
        assert statement == "ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(255)"

    def test_version_capacity_is_noop_for_sqlite(self):
        """SQLite does not enforce the declared VARCHAR length."""
        from app.database import _ensure_alembic_version_capacity

        connection = MagicMock()
        connection.dialect.name = "sqlite"

        _ensure_alembic_version_capacity(connection)

        connection.execute.assert_not_called()

    def test_alembic_upgrade_stamps_fresh_database(self, tmp_path):
        """Test that _run_alembic_upgrade stamps a fresh database to head."""
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory
        from sqlalchemy import create_engine, inspect, text

        from app.database import Base, _run_alembic_upgrade

        # Determine the expected head revision dynamically
        migrations_dir = str(Path(__file__).resolve().parent.parent / "migrations")
        alembic_cfg = Config()
        alembic_cfg.set_main_option("script_location", migrations_dir)
        script = ScriptDirectory.from_config(alembic_cfg)
        expected_head = script.get_heads()[0]

        db_path = str(tmp_path / "fresh_alembic.db")
        engine = create_engine(f"sqlite:///{db_path}")

        # Create all tables (simulates Base.metadata.create_all)
        Base.metadata.create_all(bind=engine)

        # Run Alembic upgrade — should stamp to head (not run migrations)
        _run_alembic_upgrade(engine)

        # Verify alembic_version table exists and has a revision
        inspector = inspect(engine)
        assert "alembic_version" in inspector.get_table_names()
        version_column = next(
            column for column in inspector.get_columns("alembic_version") if column["name"] == "version_num"
        )
        assert version_column["type"].length == 255

        with engine.connect() as conn:
            result = conn.execute(text("SELECT version_num FROM alembic_version"))
            row = result.fetchone()
            assert row is not None
            # Should be stamped to the latest revision
            assert row[0] == expected_head

        engine.dispose()

    def test_alembic_upgrade_applies_pending_migrations(self, tmp_path):
        """Test that _run_alembic_upgrade applies pending migrations to a tracked DB."""
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory
        from sqlalchemy import create_engine, inspect, text

        from app.database import _run_alembic_upgrade

        # Determine the expected head revision dynamically
        migrations_dir = str(Path(__file__).resolve().parent.parent / "migrations")
        alembic_cfg = Config()
        alembic_cfg.set_main_option("script_location", migrations_dir)
        script = ScriptDirectory.from_config(alembic_cfg)
        expected_head = script.get_heads()[0]

        db_path = str(tmp_path / "tracked_alembic.db")
        engine = create_engine(f"sqlite:///{db_path}")

        # Create a database that represents the schema at revision 006:
        # - files table WITH detail, file_paths, dedup, search fields, but WITHOUT ocr_quality_score
        # - processing_logs WITH detail column
        # - alembic_version table pointing to 006
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE files ("
                    "id INTEGER PRIMARY KEY, "
                    "filehash VARCHAR NOT NULL, "
                    "original_filename VARCHAR, "
                    "local_filename VARCHAR NOT NULL, "
                    "original_file_path VARCHAR, "
                    "processed_file_path VARCHAR, "
                    "file_size INTEGER NOT NULL, "
                    "mime_type VARCHAR, "
                    "is_duplicate BOOLEAN DEFAULT 0 NOT NULL, "
                    "duplicate_of_id INTEGER, "
                    "ocr_text TEXT, "
                    "ai_metadata TEXT, "
                    "document_title VARCHAR, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE processing_logs ("
                    "id INTEGER PRIMARY KEY, "
                    "file_id INTEGER, "
                    "task_id VARCHAR, "
                    "step_name VARCHAR, "
                    "status VARCHAR, "
                    "message VARCHAR, "
                    "detail TEXT, "
                    "timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE file_processing_steps ("
                    "id INTEGER PRIMARY KEY, "
                    "file_id INTEGER NOT NULL, "
                    "step_name VARCHAR NOT NULL, "
                    "status VARCHAR NOT NULL, "
                    "started_at DATETIME, "
                    "completed_at DATETIME, "
                    "error_message TEXT, "
                    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                    "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('006_add_detail_column')"))

        # Verify ocr_quality_score does NOT exist yet
        inspector = inspect(engine)
        columns_before = {col["name"] for col in inspector.get_columns("files")}
        assert "ocr_quality_score" not in columns_before

        # Run Alembic upgrade — should apply 007 (adds ocr_quality_score) and 008 (indexes)
        _run_alembic_upgrade(engine)

        # Verify ocr_quality_score was added by migration 007
        inspector = inspect(engine)
        columns_after = {col["name"] for col in inspector.get_columns("files")}
        assert "ocr_quality_score" in columns_after

        # Verify alembic_version was updated to head
        with engine.connect() as conn:
            result = conn.execute(text("SELECT version_num FROM alembic_version"))
            row = result.fetchone()
            assert row is not None
            assert row[0] == expected_head

        engine.dispose()

    def test_alembic_upgrade_idempotent(self, tmp_path):
        """Test that calling _run_alembic_upgrade multiple times is safe."""
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory
        from sqlalchemy import create_engine, text

        from app.database import Base, _run_alembic_upgrade

        # Determine the expected head revision dynamically
        migrations_dir = str(Path(__file__).resolve().parent.parent / "migrations")
        alembic_cfg = Config()
        alembic_cfg.set_main_option("script_location", migrations_dir)
        script = ScriptDirectory.from_config(alembic_cfg)
        expected_head = script.get_heads()[0]

        db_path = str(tmp_path / "idempotent_alembic.db")
        engine = create_engine(f"sqlite:///{db_path}")
        Base.metadata.create_all(bind=engine)

        # Run multiple times — should not raise
        _run_alembic_upgrade(engine)
        _run_alembic_upgrade(engine)
        _run_alembic_upgrade(engine)

        # Verify revision is still head
        with engine.connect() as conn:
            result = conn.execute(text("SELECT version_num FROM alembic_version"))
            row = result.fetchone()
            assert row is not None
            assert row[0] == expected_head

        engine.dispose()

    def test_all_migration_revisions_exist(self):
        """Test that all expected Alembic migration revisions are present."""
        from pathlib import Path

        migrations_dir = Path(__file__).resolve().parent.parent / "migrations" / "versions"
        migration_files = sorted(migrations_dir.glob("*.py"))

        expected_prefixes = [
            "001_file_processing_steps",
            "002_add_file_paths",
            "003_add_deduplication_support",
            "004_add_search_fields",
            "005_add_saved_searches",
            "006_add_detail_column",
            "007_add_ocr_quality_drop_filehash_unique",
            "008_add_performance_indexes",
        ]

        migration_names = [f.stem for f in migration_files]
        for prefix in expected_prefixes:
            assert prefix in migration_names, f"Missing Alembic migration: {prefix}"

    def test_migration_chain_is_connected(self):
        """Test that the Alembic migration chain is properly connected."""
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory

        migrations_dir = str(Path(__file__).resolve().parent.parent / "migrations")
        alembic_cfg = Config()
        alembic_cfg.set_main_option("script_location", migrations_dir)

        script = ScriptDirectory.from_config(alembic_cfg)

        # Walk the chain from base to head — should not raise
        revisions = list(script.walk_revisions())
        # At least 8 migrations should exist (001 through 008)
        assert len(revisions) >= 8

        # Count migration files to verify consistency
        versions_dir = Path(migrations_dir) / "versions"
        migration_files = [f for f in versions_dir.glob("*.py") if not f.name.startswith("__")]
        assert len(revisions) == len(migration_files)

        # Verify head is reachable
        heads = script.get_heads()
        assert len(heads) == 1  # Should be a single linear chain


@pytest.mark.unit
class TestEnginePoolConfiguration:
    """Tests for database engine pool configuration (pool class and options)."""

    def test_sqlite_engine_uses_null_pool(self):
        """SQLite engines must use NullPool to prevent QueuePool exhaustion."""
        from sqlalchemy.pool import NullPool

        from app.database import engine

        # The test environment uses SQLite, so NullPool should be in effect.
        assert isinstance(engine.pool, NullPool)

    def test_create_engine_sqlite_null_pool(self):
        """Explicitly create a SQLite engine to confirm NullPool is applied."""
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool

        test_engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=NullPool,
        )
        assert isinstance(test_engine.pool, NullPool)
        test_engine.dispose()

    def test_pool_settings_exist_in_config(self):
        """Verify that pool tuning settings are exposed through config."""
        from app.config import settings

        assert hasattr(settings, "db_pool_size")
        assert hasattr(settings, "db_max_overflow")
        assert hasattr(settings, "db_pool_timeout")
        assert hasattr(settings, "db_pool_recycle")

    def test_pool_settings_have_sensible_defaults(self):
        """Default pool settings should be larger than SQLAlchemy's built-in defaults."""
        from app.config import settings

        # SQLAlchemy defaults: pool_size=5, max_overflow=10
        assert settings.db_pool_size >= 10
        assert settings.db_max_overflow >= 20
        assert settings.db_pool_timeout >= 30
        assert settings.db_pool_recycle >= 1800


@pytest.mark.unit
class TestPostgresqlConnectArgs:
    """A database server that vanishes with its host must be noticed quickly (#902)."""

    def test_libpq_accepts_the_settings(self):
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        from app.database import make_url, postgresql_connect_args

        args = postgresql_connect_args(make_url("postgresql+psycopg://u:p@db/app"))

        assert conninfo_to_dict(make_conninfo(**args)) == {name: str(value) for name, value in args.items()}
        detected_after = args["keepalives_idle"] + args["keepalives_interval"] * args["keepalives_count"]
        assert detected_after <= 30
        assert args["tcp_user_timeout"] <= 30_000

    def test_the_database_url_wins(self):
        from app.database import make_url, postgresql_connect_args

        args = postgresql_connect_args(make_url("postgresql://db/app?connect_timeout=3"))

        assert "connect_timeout" not in args
        assert args["keepalives"] == 1

    def test_queries_are_not_compiled_before_they_run(self):
        """Compiling took 2 to 6 seconds per query on files and froze the web server."""
        from app.database import make_url, postgresql_connect_args

        assert "jit=off" in str(postgresql_connect_args(make_url("postgresql://db/app"))["options"])
        assert "options" not in postgresql_connect_args(make_url("postgresql://db/app?options=-cjit%3Don"))
