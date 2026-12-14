"""Tests for isolated backup restore verification (issue #1191).

Covers the PostgreSQL restore path (scratch database on a separate server),
the ``verify_backup_restore`` Celery task and how ``create_backup`` defers
PostgreSQL verification to that task.  ``psql`` is never run against a real
server here; subprocesses are replaced by mocks or by harmless shell commands.
"""

import gzip
import hashlib
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import BackupRecord
from app.tasks import backup_tasks
from app.tasks.backup_tasks import (
    _iter_restorable_pg_lines,
    _replay_postgresql_dump,
    _verify_postgresql_archive,
    verify_backup_restore,
)

LIVE_URL = "postgresql://app:secret@live-db:5432/docuelevate"
TARGET_URL = "postgresql://verify:secret@scratch-db:5432/postgres"

PG_DUMP = (
    b"--\n-- PostgreSQL database dump\n--\n"
    b"SET statement_timeout = 0;\n"
    b"CREATE TABLE public.alembic_version (version_num character varying(32) NOT NULL);\n"
    b"ALTER TABLE public.alembic_version OWNER TO docuelevate;\n"
    b"CREATE TABLE public.notes (body text);\n"
    b"ALTER TABLE public.notes OWNER TO docuelevate;\n"
    b"COPY public.alembic_version (version_num) FROM stdin;\n"
    b"084_example\n"
    b"\\.\n"
    b"COPY public.notes (body) FROM stdin;\n"
    b"GRANT ALL ON SCHEMA public TO everyone;\n"
    b"ALTER TABLE x OWNER TO y;\n"
    b"\\.\n"
    b"REVOKE ALL ON SCHEMA public FROM PUBLIC;\n"
    b"GRANT ALL ON SCHEMA public TO docuelevate;\n"
    b"ALTER DEFAULT PRIVILEGES FOR ROLE docuelevate GRANT ALL ON TABLES TO docuelevate;\n"
    b"--\n-- PostgreSQL database dump complete\n--\n"
)


def _write_pg_archive(path: Path, payload: bytes = PG_DUMP) -> str:
    with gzip.open(path, "wb") as archive:
        archive.write(payload)
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture()
def session_factory():
    """Session factory bound to an in-memory SQLite database with all tables."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    yield factory
    Base.metadata.drop_all(engine)


@pytest.fixture()
def pg_settings():
    """Patch backup settings for an enabled PostgreSQL verification setup."""
    with patch("app.tasks.backup_tasks.settings") as mock_settings:
        mock_settings.database_url = LIVE_URL
        mock_settings.backup_restore_verification_enabled = True
        mock_settings.backup_restore_verification_postgres_url = TARGET_URL
        mock_settings.backup_restore_verification_timeout_seconds = 600
        yield mock_settings


@pytest.mark.unit
class TestRestorableLines:
    """Owner and privilege statements are skipped, row data is never touched."""

    def test_skips_ownership_and_privileges_outside_copy(self, tmp_path):
        archive = tmp_path / "backup.pgsql.gz"
        _write_pg_archive(archive)

        output = b"".join(_iter_restorable_pg_lines(archive))

        assert b"OWNER TO docuelevate" not in output
        assert b"REVOKE ALL" not in output
        assert b"GRANT ALL ON SCHEMA public TO docuelevate" not in output
        assert b"ALTER DEFAULT PRIVILEGES" not in output
        assert b"CREATE TABLE public.notes" in output
        assert b"084_example\n" in output

    def test_keeps_copy_rows_that_look_like_statements(self, tmp_path):
        archive = tmp_path / "backup.pgsql.gz"
        _write_pg_archive(archive)

        output = b"".join(_iter_restorable_pg_lines(archive))

        assert b"GRANT ALL ON SCHEMA public TO everyone;\n" in output
        assert b"ALTER TABLE x OWNER TO y;\n" in output


@pytest.mark.unit
class TestVerifyPostgresqlArchive:
    """Guard rails and result handling of the scratch-database restore."""

    def test_refuses_live_server(self, tmp_path, pg_settings):
        pg_settings.database_url = "postgresql://app:secret@Scratch-DB/docuelevate"
        archive = tmp_path / "backup.pgsql.gz"
        _write_pg_archive(archive)

        with patch("app.tasks.backup_tasks._run_psql") as run_psql:
            status, detail = _verify_postgresql_archive(archive, TARGET_URL)

        assert status == "error"
        assert "live database server" in detail
        run_psql.assert_not_called()

    def test_refuses_non_postgres_target(self, tmp_path, pg_settings):
        with patch("app.tasks.backup_tasks._run_psql") as run_psql:
            status, detail = _verify_postgresql_archive(tmp_path / "x.pgsql.gz", "sqlite:///tmp/x.db")

        assert status == "error"
        assert "postgresql://" in detail
        run_psql.assert_not_called()

    def test_invalid_url_does_not_leak_value(self, tmp_path, pg_settings):
        status, detail = _verify_postgresql_archive(tmp_path / "x.pgsql.gz", "::not a url with p4ssw0rd::")

        assert status == "error"
        assert "p4ssw0rd" not in detail

    def test_create_failure_is_error_without_restore(self, tmp_path, pg_settings):
        with (
            patch("app.tasks.backup_tasks._run_psql", side_effect=RuntimeError("permission denied")),
            patch("app.tasks.backup_tasks._replay_postgresql_dump") as replay,
        ):
            status, detail = _verify_postgresql_archive(tmp_path / "x.pgsql.gz", TARGET_URL)

        assert status == "error"
        assert "could not create a scratch database" in detail
        replay.assert_not_called()

    def test_passed_checks_tables_and_revision_then_drops(self, tmp_path, pg_settings):
        calls: list[tuple[str, str]] = []

        def fake_run_psql(url, database, sql, timeout=300):
            calls.append((database, sql))
            return "12|084_example" if sql.startswith("SELECT") else ""

        with (
            patch("app.tasks.backup_tasks._run_psql", side_effect=fake_run_psql),
            patch("app.tasks.backup_tasks._replay_postgresql_dump", return_value=("passed", "ok")) as replay,
        ):
            status, detail = _verify_postgresql_archive(tmp_path / "x.pgsql.gz", TARGET_URL)

        assert status == "passed"
        assert "12 tables" in detail and "084_example" in detail
        scratch = replay.call_args.args[2]
        assert scratch.startswith("docuelevate_restore_verify_")
        assert calls[0] == ("postgres", f'CREATE DATABASE "{scratch}"')
        assert calls[1][0] == scratch
        assert calls[-1] == ("postgres", f'DROP DATABASE IF EXISTS "{scratch}" WITH (FORCE)')
        assert "docuelevate" not in {db for db, _ in calls}

    def test_missing_revision_fails(self, tmp_path, pg_settings):
        def fake_run_psql(url, database, sql, timeout=300):
            return "3|" if sql.startswith("SELECT") else ""

        with (
            patch("app.tasks.backup_tasks._run_psql", side_effect=fake_run_psql),
            patch("app.tasks.backup_tasks._replay_postgresql_dump", return_value=("passed", "ok")),
        ):
            status, detail = _verify_postgresql_archive(tmp_path / "x.pgsql.gz", TARGET_URL)

        assert status == "failed"
        assert "Alembic revision" in detail

    def test_failed_replay_still_drops_scratch_database(self, tmp_path, pg_settings):
        run_psql = MagicMock(return_value="")
        with (
            patch("app.tasks.backup_tasks._run_psql", run_psql),
            patch("app.tasks.backup_tasks._replay_postgresql_dump", return_value=("failed", "syntax error")),
        ):
            status, detail = _verify_postgresql_archive(tmp_path / "x.pgsql.gz", TARGET_URL)

        assert (status, detail) == ("failed", "syntax error")
        assert run_psql.call_args_list[-1].args[2].startswith("DROP DATABASE IF EXISTS")

    def test_drop_failure_is_reported(self, tmp_path, pg_settings):
        def fake_run_psql(url, database, sql, timeout=300):
            if sql.startswith("DROP"):
                raise RuntimeError("database is being accessed")
            return "1|084" if sql.startswith("SELECT") else ""

        with (
            patch("app.tasks.backup_tasks._run_psql", side_effect=fake_run_psql),
            patch("app.tasks.backup_tasks._replay_postgresql_dump", return_value=("passed", "ok")),
        ):
            status, detail = _verify_postgresql_archive(tmp_path / "x.pgsql.gz", TARGET_URL)

        assert status == "passed"
        assert "Cleanup of scratch database" in detail


@pytest.mark.unit
class TestReplayPostgresqlDump:
    """The streaming replay handles success, psql errors and timeouts."""

    @staticmethod
    def _shell(script: str):
        return lambda *_args, **_kwargs: (["sh", "-c", script], dict(os.environ))

    def test_success(self, tmp_path):
        archive = tmp_path / "backup.pgsql.gz"
        _write_pg_archive(archive)
        received = tmp_path / "received.sql"

        with patch("app.tasks.backup_tasks._psql_command", self._shell(f"cat > {received}")):
            status, _ = _replay_postgresql_dump(archive, MagicMock(), "scratch", time.monotonic() + 30)

        assert status == "passed"
        assert b"OWNER TO docuelevate" not in received.read_bytes()
        assert b"CREATE TABLE public.notes" in received.read_bytes()

    def test_psql_error_is_failed_with_stderr(self, tmp_path):
        archive = tmp_path / "backup.pgsql.gz"
        _write_pg_archive(archive, PG_DUMP * 2000)

        with patch(
            "app.tasks.backup_tasks._psql_command",
            self._shell('echo "ERROR: relation exists" >&2; exit 3'),
        ):
            status, detail = _replay_postgresql_dump(archive, MagicMock(), "scratch", time.monotonic() + 30)

        assert status == "failed"
        assert "relation exists" in detail

    def test_timeout_is_error(self, tmp_path):
        archive = tmp_path / "backup.pgsql.gz"
        _write_pg_archive(archive)

        with patch("app.tasks.backup_tasks._psql_command", self._shell("sleep 30")):
            status, detail = _replay_postgresql_dump(archive, MagicMock(), "scratch", time.monotonic() + 0.5)

        assert status == "error"
        assert "timed out" in detail

    def test_psql_command_keeps_password_off_command_line(self):
        from sqlalchemy.engine.url import make_url

        cmd, env = backup_tasks._psql_command(make_url(TARGET_URL), "scratch", "-q")

        assert "secret" not in " ".join(cmd)
        assert env["PGPASSWORD"] == "secret"
        assert cmd[:2] == ["psql", "-X"]
        assert ["-d", "scratch"] == cmd[cmd.index("-d") : cmd.index("-d") + 2]


@pytest.mark.unit
class TestVerifyBackupRestoreTask:
    """The scheduled task picks an archive, verifies it and stores the result."""

    def _add_record(self, factory, path: Path, checksum: str, **kwargs) -> int:
        with factory() as db:
            rec = BackupRecord(
                filename=path.name,
                local_path=str(path),
                backup_type=kwargs.pop("backup_type", "weekly"),
                size_bytes=path.stat().st_size if path.exists() else 0,
                checksum=checksum,
                status=kwargs.pop("status", "ok"),
            )
            db.add(rec)
            db.commit()
            return rec.id

    def test_disabled(self, pg_settings):
        pg_settings.backup_restore_verification_enabled = False
        assert verify_backup_restore() == {"status": "disabled"}

    def test_no_backup(self, pg_settings, session_factory):
        with patch("app.tasks.backup_tasks.SessionLocal", session_factory):
            assert verify_backup_restore() == {"status": "no_backup"}

    def test_not_configured(self, tmp_path, pg_settings, session_factory):
        pg_settings.backup_restore_verification_postgres_url = None
        archive = tmp_path / "backup_weekly_1.pgsql.gz"
        self._add_record(session_factory, archive, _write_pg_archive(archive))

        with patch("app.tasks.backup_tasks.SessionLocal", session_factory):
            assert verify_backup_restore() == {"status": "not_configured"}

    def test_verifies_newest_pg_archive_and_stores_result(self, tmp_path, pg_settings, session_factory):
        older = tmp_path / "backup_weekly_1.pgsql.gz"
        older_id = self._add_record(session_factory, older, _write_pg_archive(older))
        newer = tmp_path / "backup_daily_2.pgsql.gz"
        newer_id = self._add_record(session_factory, newer, _write_pg_archive(newer), backup_type="daily")

        with (
            patch("app.tasks.backup_tasks.SessionLocal", session_factory),
            patch("app.tasks.backup_tasks._verify_postgresql_archive", return_value=("passed", "restored")) as verify,
        ):
            result = verify_backup_restore()

        assert result["verification_status"] == "passed"
        assert verify.call_args.args == (newer, TARGET_URL)
        with session_factory() as db:
            rec = db.get(BackupRecord, newer_id)
            assert rec.verification_status == "passed"
            assert rec.verification_detail == "restored"
            assert rec.verification_at is not None
            assert rec.status == "ok"
            assert db.get(BackupRecord, older_id).verification_status is None

    def test_failed_restore_keeps_record_status(self, tmp_path, pg_settings, session_factory):
        archive = tmp_path / "backup_weekly_1.pgsql.gz"
        rec_id = self._add_record(session_factory, archive, _write_pg_archive(archive))

        with (
            patch("app.tasks.backup_tasks.SessionLocal", session_factory),
            patch("app.tasks.backup_tasks._verify_postgresql_archive", return_value=("failed", "bad dump")),
        ):
            result = verify_backup_restore(record_id=rec_id)

        assert result["verification_status"] == "failed"
        with session_factory() as db:
            rec = db.get(BackupRecord, rec_id)
            assert rec.verification_status == "failed"
            assert rec.status == "ok"

    def test_corrupt_archive_is_marked_failed_without_restore(self, tmp_path, pg_settings, session_factory):
        archive = tmp_path / "backup_weekly_1.pgsql.gz"
        _write_pg_archive(archive)
        rec_id = self._add_record(session_factory, archive, "0" * 64)

        with (
            patch("app.tasks.backup_tasks.SessionLocal", session_factory),
            patch("app.tasks.backup_tasks._verify_postgresql_archive") as verify,
        ):
            result = verify_backup_restore(record_id=rec_id)

        verify.assert_not_called()
        assert result["verification_status"] == "failed"
        with session_factory() as db:
            rec = db.get(BackupRecord, rec_id)
            assert rec.status == "failed"
            assert "checksum" in rec.verification_detail

    def test_sqlite_archive_uses_sqlite_replay(self, tmp_path, pg_settings, session_factory):
        pg_settings.database_url = "sqlite:////tmp/app.db"
        archive = tmp_path / "backup_daily_1.db.gz"
        with gzip.open(archive, "wb") as fh:
            fh.write(b"BEGIN TRANSACTION;\nCREATE TABLE t (id INTEGER);\nCOMMIT;\n")
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        self._add_record(session_factory, archive, checksum)

        with patch("app.tasks.backup_tasks.SessionLocal", session_factory):
            result = verify_backup_restore()

        assert result["verification_status"] == "passed"


@pytest.mark.unit
def test_create_backup_defers_pg_verification_to_scheduled_task(tmp_path):
    """With a verification server configured, create_backup leaves the result for the weekly task."""
    from app.tasks.backup_tasks import create_backup

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    def fake_pg_dump(db_url: str, dest: Path) -> None:
        with gzip.open(str(dest), "wb") as gz:
            gz.write(PG_DUMP)

    with (
        patch("app.tasks.backup_tasks.settings") as mock_settings,
        patch("app.tasks.backup_tasks._backup_dir", return_value=backup_dir),
        patch("app.tasks.backup_tasks._dump_postgresql", side_effect=fake_pg_dump),
        patch("app.tasks.backup_tasks._upload_remote", return_value=None),
        patch("app.tasks.backup_tasks._apply_retention"),
        patch("app.tasks.backup_tasks._prune_remote_backups"),
        patch("app.tasks.backup_tasks.SessionLocal") as mock_sl,
    ):
        mock_settings.backup_enabled = True
        mock_settings.backup_restore_verification_enabled = True
        mock_settings.backup_restore_verification_postgres_url = TARGET_URL
        mock_settings.database_url = LIVE_URL
        mock_db = MagicMock()
        mock_sl.return_value.__enter__ = MagicMock(return_value=mock_db)
        mock_sl.return_value.__exit__ = MagicMock(return_value=False)
        result = create_backup("daily")

    assert result["status"] == "ok"
    candidate = mock_db.add.call_args.args[0]
    assert candidate.verification_status is None


def _local_postgres_available() -> bool:
    return bool(os.environ.get("DOCUELEVATE_TEST_PG_VERIFY_URL")) and shutil.which("psql") is not None


@pytest.mark.integration
@pytest.mark.skipif(not _local_postgres_available(), reason="set DOCUELEVATE_TEST_PG_VERIFY_URL to a scratch server")
def test_real_restore_against_scratch_server(tmp_path, pg_settings):
    """End-to-end restore of a real pg_dump-style archive on a disposable server."""
    target = os.environ["DOCUELEVATE_TEST_PG_VERIFY_URL"]
    archive = tmp_path / "backup.pgsql.gz"
    _write_pg_archive(archive)

    status, detail = _verify_postgresql_archive(archive, target)

    assert status == "passed", detail
    leftovers = subprocess.run(  # noqa: S603
        ["psql", target, "-tAc", "SELECT count(*) FROM pg_database WHERE datname LIKE 'docuelevate_restore_verify_%'"],  # noqa: S607
        capture_output=True,
        check=True,
    )
    assert leftovers.stdout.strip() == b"0"
