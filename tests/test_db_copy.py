"""Offline database migration through the public Click command."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from click.testing import CliRunner, Result
from sqlalchemy.pool import NullPool

from app.cli import cli
from app.database import _run_alembic_upgrade
from app.models import Base
from app.utils import db_copy
from app.utils.encryption import decrypt_value, encrypt_value, reset_cipher_cache

pytestmark = pytest.mark.integration
_CREDENTIAL = json.dumps({"refresh_token": "fixture-only"})
_EDITED = datetime(2026, 1, 5, 10, 30)


def _database(path: Path) -> sa.Engine:
    return sa.create_engine(sa.URL.create("sqlite", database=path.as_posix()), poolclass=NullPool)


@pytest.fixture
def lite(tmp_path: Path) -> sa.Engine:
    """Create the same schema and Alembic stamp as a fresh lite installation."""
    engine = _database(tmp_path / "lite.db")
    Base.metadata.create_all(engine)
    _run_alembic_upgrade(engine)
    reset_cipher_cache()
    encrypted = encrypt_value(_CREDENTIAL)
    assert encrypted and encrypted.startswith("enc:")
    tables = Base.metadata.tables
    with engine.begin() as conn:
        conn.execute(tables["tenants"].insert(), {"id": "tenant", "name": "Example"})
        conn.execute(tables["tribes"].insert(), {"id": "tribe", "tenant_id": "tenant", "name": "My Tribe"})
        conn.execute(
            tables["local_users"].insert(),
            [
                {"id": i, "email": f"{user}@example.org", "username": user, "hashed_password": "fixture"}
                for i, user in [(4, "alice"), (31, "bob")]
            ],
        )
        conn.execute(tables["application_settings"].insert(), {"key": "enable_search", "value": "false"})
        conn.execute(
            tables["user_integrations"].insert(),
            {
                "id": 11,
                "owner_id": "alice",
                "direction": "SOURCE",
                "name": "Archive",
                "integration_type": "DROPBOX",
                "credentials": encrypted,
            },
        )
        conn.execute(
            tables["files"].insert(),
            [
                {
                    "id": i,
                    "owner_id": owner,
                    "tenant_id": "tenant",
                    "tribe_id": "tribe",
                    "is_private": i == 1,
                    "filehash": "sample",
                    "local_filename": f"/data/workdir/{i}.pdf",
                    "file_size": 1024,
                    "source_integration_id": 11 if i == 1 else None,
                    "duplicate_of_id": 9 if i == 1 else None,
                }
                for i, owner in [(1, "alice"), (9, "bob")]
            ],
        )
        conn.execute(
            tables["document_comments"].insert(),
            [
                {
                    "id": i,
                    "file_id": 1,
                    "user_id": "alice",
                    "body": "sample",
                    "parent_id": parent,
                    "updated_at": _EDITED,
                }
                for i, parent in [(2, 8), (8, None)]
            ],
        )
    return engine


def _copy(lite: sa.Engine, destination: sa.Engine, *options: str) -> Result:
    args = ["db", "copy", "--from", str(lite.url), "--to", str(destination.url), *options]
    return CliRunner().invoke(cli, args)


def test_copy_preserves_every_table_and_encrypted_credentials(
    lite: sa.Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise forward links across batches, two owners and the target URL environment variable."""
    monkeypatch.setattr(db_copy, "_BATCH_SIZE", 1)
    target = _database(tmp_path / "full.db")
    result = CliRunner().invoke(
        cli,
        ["--format", "json", "db", "copy", "--from", str(lite.url)],
        env={"DOCUELEVATE_DB_COPY_TO": str(target.url)},
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert {row["Table"] for row in rows} == set(Base.metadata.tables)
    assert all(row["Source"] == row["Target"] for row in rows)
    counts = {row["Table"]: row["Source"] for row in rows}
    assert counts["local_users"] == counts["files"] == counts["document_comments"] == 2
    assert counts["user_integrations"] == counts["application_settings"] == 1
    assert "fixture-only" not in result.output
    reset_cipher_cache()
    with lite.connect() as src, target.connect() as dst:
        for table in Base.metadata.sorted_tables:
            query = sa.select(table).order_by(*table.primary_key)
            assert src.execute(query).all() == dst.execute(query).all(), table.name
        revision = sa.text("SELECT version_num FROM alembic_version")
        assert src.scalar(revision) == dst.scalar(revision)
        credentials = dst.scalar(sa.select(Base.metadata.tables["user_integrations"].c.credentials))
        assert credentials not in result.output
        assert decrypt_value(credentials) == _CREDENTIAL
        assert not dst.exec_driver_sql("PRAGMA foreign_key_check").all()


def test_upgrade_tracked_empty_target_before_copy(lite: sa.Engine, tmp_path: Path) -> None:
    """The version row alone is allowed and the pending migration must actually run."""
    target = _database(tmp_path / "full.db")
    Base.metadata.create_all(target)
    _run_alembic_upgrade(target)
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    head = ScriptDirectory.from_config(config).get_current_head()
    # Step back one revision from whatever head is, so the test does not pin a migration.
    with target.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "-1")
    assert _revision(target) != head
    result = _copy(lite, target)
    assert result.exit_code == 0, result.output
    assert _revision(target) == head
    for table in ("files", "local_users"):
        assert _columns(target, table) == _columns(lite, table)


def _columns(engine: sa.Engine, table: str) -> set[str]:
    return {col["name"] for col in sa.inspect(engine).get_columns(table)}


def _revision(engine: sa.Engine) -> str | None:
    with engine.connect() as conn:
        return conn.scalar(sa.text("SELECT version_num FROM alembic_version"))


def test_refuse_populated_target_and_force_replaces_rows(lite: sa.Engine, tmp_path: Path) -> None:
    """Repeated copies require explicit consent even with non-overlapping primary keys."""
    target = _database(tmp_path / "full.db")
    Base.metadata.create_all(target)
    settings = Base.metadata.tables["application_settings"]
    with target.begin() as conn:
        conn.execute(settings.insert(), {"id": 42, "key": "existing"})
    result = _copy(lite, target)
    assert result.exit_code != 0 and "--force" in result.output
    assert "alembic_version" not in sa.inspect(target).get_table_names()
    with target.connect() as conn:
        assert conn.scalars(sa.select(settings.c.key)).all() == ["existing"]
    for _ in range(2):
        result = _copy(lite, target, "--force")
        assert result.exit_code == 0, result.output
        with target.connect() as conn:
            assert conn.scalars(sa.select(settings.c.key)).all() == ["enable_search"]


def test_mismatch_prints_counts_and_rolls_back_replacement(lite: sa.Engine, tmp_path: Path) -> None:
    """Simulate a target silently discarding an insert, even though the batch succeeded."""
    target = _database(tmp_path / "full.db")
    Base.metadata.create_all(target)
    with target.begin() as conn:
        conn.exec_driver_sql("INSERT INTO documents (id, filename) VALUES (42, 'keep.pdf')")
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_setting BEFORE INSERT ON application_settings BEGIN SELECT RAISE(IGNORE); END"
        )
    result = _copy(lite, target, "--force")
    assert result.exit_code != 0 and "rolled back" in result.output
    assert "application_settings 1 0" in " ".join(result.output.split())
    assert "files 2 2" in " ".join(result.output.split())
    with target.connect() as conn:
        assert conn.scalar(sa.text("SELECT filename FROM documents")) == "keep.pdf"
        assert conn.scalar(sa.text("SELECT count(*) FROM files")) == 0


def test_dry_run_and_invalid_paths_do_not_change_either_database(lite: sa.Engine, tmp_path: Path) -> None:
    """Preview counts without creating a target, and never replace the source itself."""
    missing = _database(tmp_path / "missing.db")
    result = _copy(lite, missing, "--dry-run")
    assert result.exit_code == 0, result.output
    assert "files 2 0" in " ".join(result.output.split())
    assert _copy(missing, lite, "--force").exit_code != 0
    assert _copy(lite, lite, "--force").exit_code != 0
    assert not (tmp_path / "missing.db").exists()
    with lite.connect() as src:
        assert src.scalar(sa.text("SELECT count(*) FROM local_users")) == 2


def test_outdated_source_cannot_replace_target(lite: sa.Engine, tmp_path: Path) -> None:
    """The operator must update lite first. Its migration history is never copied."""
    with lite.begin() as conn:
        conn.exec_driver_sql("UPDATE alembic_version SET version_num = 'older'")
    target = _database(tmp_path / "full.db")
    result = _copy(lite, target, "--force")
    assert result.exit_code != 0 and "Update lite" in result.output
    assert not (tmp_path / "full.db").exists()


def test_preview_rejects_broken_references(lite: sa.Engine, tmp_path: Path) -> None:
    """Lite may have accepted references that PostgreSQL cannot import."""
    with lite.begin() as conn:
        conn.exec_driver_sql("DELETE FROM document_comments WHERE id = 8")
    result = _copy(lite, _database(tmp_path / "full.db"), "--dry-run")
    assert result.exit_code != 0 and "foreign_key_check" in result.output


def test_postgresql_sequence_resets_preserve_deleted_password_ids(lite: sa.Engine) -> None:
    """Use the highest assigned SQLite password ID, including any deleted since the last unlock."""
    tables = Base.metadata.tables
    passwords = tables["pdf_passwords"]
    target = Mock(spec=sa.Connection)
    target.execute.return_value.one.side_effect = [
        ("public.local_users_id_seq", 31),
        ("public.documents_id_seq", None),
        ("public.pdf_passwords_id_seq", None),
    ]
    with lite.begin() as src:
        src.execute(passwords.insert(), {"id": 63, "owner_id": "alice", "label": "old", "password_encrypted": "stub"})
        src.execute(passwords.delete())
        db_copy._reset_sequences(src, target, [tables["local_users"], tables["documents"], passwords])
    restarts = [str(call.args[0]) for call in target.execute.call_args_list if isinstance(call.args[0], sa.DDL)]
    assert restarts == [
        "ALTER SEQUENCE public.local_users_id_seq RESTART WITH 32",
        "ALTER SEQUENCE public.documents_id_seq RESTART WITH 1",
        "ALTER SEQUENCE public.pdf_passwords_id_seq RESTART WITH 64",
    ]


def test_postgresql_failure_hides_passwords_and_driver_details(
    lite: sa.Engine, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither a malformed URL nor an exception echoing the full DSN may reveal credentials."""
    url = "postgresql://test:private%25pass@example.invalid/test"
    args = ["db", "copy", "--from", str(lite.url), "--to"]
    with patch("psycopg.connect", side_effect=RuntimeError(f"{url} private%pass")) as connect:
        result = CliRunner().invoke(cli, [*args, url])
        connect.assert_called_once()
    assert result.exit_code != 0 and "RuntimeError" in result.output
    invalid = CliRunner().invoke(cli, [*args, url.replace(".invalid/", ".invalid:bad/")])
    assert invalid.exit_code != 0
    assert "private" not in result.output + invalid.output + caplog.text
