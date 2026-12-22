"""Comparing a restored database with the restored files (#1663)."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from sqlalchemy.orm import Session, sessionmaker

from app import database
from app.cli import cli
from app.config import settings
from app.models import FileRecord

BEFORE = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
DATABASE_AT = "2026-12-22T02:55:00+00:00"
FILES_FROM = "2026-12-22T02:00:00+00:00"
FILES_UNTIL = "2026-12-22T02:50:00+00:00"


@pytest.fixture()
def restored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_session: Session) -> Path:
    """Three documents with original and processed copy, restored to another folder than the stored one."""
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(settings, "workdir", "/workdir")
    for folder in ("original", "processed"):
        (tmp_path / folder).mkdir()
    for number in (1, 2, 3):
        _document(db_session, tmp_path, number)
    return tmp_path


def _document(db: Session, folder: Path, number: int, *, created: datetime = BEFORE, **values: object) -> None:
    data = f"letter {number}".encode()
    _write(folder / "original" / f"{number}.pdf", data)
    _write(folder / "processed" / f"private-name-{number}.pdf", data + b" with metadata")
    columns = {
        "id": number,
        "owner_id": "alice",
        "filehash": hashlib.sha256(data).hexdigest(),
        "local_filename": f"/workdir/tmp/{number}.pdf",
        "original_file_path": f"/workdir/original/{number}.pdf",
        "processed_file_path": f"/workdir/processed/private-name-{number}.pdf",
        "file_size": len(data),
        "created_at": created,
    }
    db.add(FileRecord(**{**columns, **values}))
    db.commit()


def _write(path: Path, data: bytes, changed: datetime = BEFORE) -> None:
    path.write_bytes(data)
    os.utime(path, (changed.timestamp(), changed.timestamp()))


def _run(folder: Path, *extra: str, fmt: str = "json", database_at: str = DATABASE_AT) -> Result:
    times = ["--database-at", database_at, "--files-from", FILES_FROM, "--files-until", FILES_UNTIL]
    return CliRunner().invoke(cli, ["--format", fmt, "restore-check", *times, "--workdir", str(folder), *extra])


def _found(result: Result) -> dict[str, list[int]]:
    return {name: ids for name, ids in json.loads(result.stdout)["file_ids"].items() if ids}


def test_matching_backups(restored: Path) -> None:
    result = _run(restored, "--expected-documents", "3")
    report = json.loads(result.stdout)
    assert result.exit_code == 0
    assert (report["outcome"], report["documents"], report["files_read"], report["hashes_compared"]) == (
        "match",
        3,
        6,
        3,
    )
    assert report["count_checked"] is True
    assert _found(result) == {}


def test_a_missing_file_is_a_difference(restored: Path) -> None:
    (restored / "processed" / "private-name-2.pdf").unlink()
    result = _run(restored)
    assert result.exit_code == 1
    assert _found(result) == {"missing": [2]}
    assert "private-name" not in _run(restored, fmt="table").output


def test_documents_from_the_time_between_the_backups_are_named_as_such(restored: Path, db_session: Session) -> None:
    _document(db_session, restored, 4, created=datetime(2026, 12, 22, 2, 30, tzinfo=UTC))
    (restored / "original" / "4.pdf").unlink()
    _write(restored / "original" / "late.pdf", b"new", datetime(2026, 12, 22, 3, 0, tzinfo=UTC))
    result = _run(restored)
    assert result.exit_code == 3
    assert json.loads(result.stdout)["outcome"] == "time_gap"
    assert _found(result) == {"newer_than_files": [4], "newer_than_database": [0]}


def test_damaged_files_are_found(restored: Path) -> None:
    (restored / "original" / "1.pdf").write_bytes(b"letter X")
    (restored / "processed" / "private-name-3.pdf").write_bytes(b"")
    result = _run(restored)
    assert result.exit_code == 1
    assert _found(result) == {"changed": [1], "empty": [3]}
    assert _found(_run(restored, "--no-hashes")) == {"empty": [3]}


def test_an_unlocked_copy_keeps_the_hash_of_the_protected_file(restored: Path, db_session: Session) -> None:
    _document(db_session, restored, 4, original_file_path="/workdir/original/4.unlocked.pdf", filehash="0" * 64)
    (restored / "original" / "4.pdf").rename(restored / "original" / "4.unlocked.pdf")
    assert _run(restored).exit_code == 0


def test_a_wrong_count_is_a_difference(restored: Path) -> None:
    result = _run(restored, "--expected-documents", "5")
    assert result.exit_code == 1
    assert _found(result) == {"count_differs": [-2]}


def test_an_empty_volume_never_passes(restored: Path, db_session: Session) -> None:
    db_session.query(FileRecord).delete()
    db_session.commit()
    result = _run(restored)
    assert result.exit_code == 1
    assert "nothing_checked" in _found(result)


def test_paths_outside_the_folder_are_not_read(restored: Path, db_session: Session, tmp_path_factory) -> None:
    secret = tmp_path_factory.mktemp("other") / "secret.pdf"
    secret.write_bytes(b"secret")
    (restored / "original" / "link.pdf").symlink_to(secret)
    _document(db_session, restored, 4, original_file_path="/workdir/original/link.pdf")
    _document(db_session, restored, 5, original_file_path="/workdir/original/../../other/secret.pdf")
    _document(db_session, restored, 6, original_file_path="/etc/hostname")
    assert _found(_run(restored))["outside"] == [4, 5, 6]


def test_a_sample_checks_only_its_documents(restored: Path, tmp_path: Path) -> None:
    (restored / "original" / "3.pdf").unlink()
    ids = tmp_path / "ids.txt"
    ids.write_text("1\n2\n")
    result = _run(restored, "--ids-from", str(ids))
    assert result.exit_code == 0
    assert json.loads(result.stdout)["documents"] == 2
    ids.write_text("1\n99\n")
    assert _found(_run(restored, "--ids-from", str(ids))) == {"missing": [99]}


@pytest.mark.parametrize("database_at", ["2026-12-22T02:55:00", "yesterday", "2999-01-01T00:00:00+00:00"])
def test_unclear_times_are_refused(restored: Path, database_at: str) -> None:
    assert _run(restored, database_at=database_at).exit_code == 2


def test_old_records_and_leftover_files_are_only_noted(restored: Path, db_session: Session) -> None:
    _document(db_session, restored, 4, original_file_path=None, processed_file_path=None)
    result = _run(restored)
    assert result.exit_code == 0
    assert _found(result) == {"without_path": [4], "without_record": [0, 0]}
