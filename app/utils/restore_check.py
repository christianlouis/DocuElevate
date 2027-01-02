"""Compare a restored database with the restored work directory (#1663). Reads only, never repairs."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Row

from app import database
from app.models import FileRecord
from app.utils.pdf_unlock import UNLOCKED_SUFFIX

logger = logging.getLogger(__name__)

_PAGE_SIZE = 500
_PATHS = (
    "original_file_path",
    "sent_file_path",
    "processed_file_path",
    "original_pdfa_path",
    "processed_pdfa_path",
    "scan_archive_path",
)
_FOLDERS = ("original", "processed")

MATCH, TIME_GAP, DIFFERENT = "match", "time_gap", "different"

# What the check can find. Only these two are explained by the time between the two backups.
_EXPLAINED = ("newer_than_files", "newer_than_database")
_PROBLEMS = ("missing", "empty", "changed", "outside", "count_differs", "nothing_checked")
# Worth a look, but no sign of a loss: old installations have such records and files, too.
_NOTES = ("without_path", "without_record")


@dataclass(frozen=True)
class RecoveryPoint:
    """When the two backups were taken. A file backup is an interval, because it reads for minutes or hours."""

    database_at: datetime
    files_from: datetime
    files_until: datetime

    def __post_init__(self) -> None:
        times = (self.database_at, self.files_from, self.files_until)
        if any(value.tzinfo is None for value in times):
            raise ValueError("a time has no time zone")
        if self.files_until < self.files_from:
            raise ValueError("the file backup ends before it starts")
        if max(times) > datetime.now(UTC):
            raise ValueError("a time is in the future")


@dataclass
class RestoreReport:
    """Numbers and document ids. File names stay out, because they often say what a letter is about."""

    documents: int = 0
    files: int = 0
    hashes: int = 0
    findings: dict[str, list[int]] = field(
        default_factory=lambda: {name: [] for name in (*_EXPLAINED, *_PROBLEMS, *_NOTES)}
    )

    @property
    def outcome(self) -> str:
        if any(self.findings[name] for name in _PROBLEMS):
            return DIFFERENT
        return TIME_GAP if any(self.findings[name] for name in _EXPLAINED) else MATCH


def _records(ids: set[int] | None) -> Iterator[Row[Any]]:
    """Yield all records, also those in the trash, without holding a connection while files are read."""
    last_id = 0
    columns = [getattr(FileRecord, name) for name in _PATHS]
    while True:
        with database.SessionLocal() as db:
            rows = (
                db.query(FileRecord.id, FileRecord.filehash, FileRecord.file_size, FileRecord.created_at, *columns)
                .filter(FileRecord.id > last_id)
                .order_by(FileRecord.id)
                .limit(_PAGE_SIZE)
                .all()
            )
        for row in rows:
            last_id = row.id
            if ids is None or row.id in ids:
                yield row
        if len(rows) < _PAGE_SIZE:
            return


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _file_state(
    path: Path, folder: Path, row: Row[Any], column: str, report: RestoreReport, hashes: bool
) -> str | None:
    """Return what is wrong with one stored path, or None."""
    if path.is_symlink() or not path.resolve().is_relative_to(folder):
        return "outside"
    if not path.is_file():
        return "missing"
    report.files += 1
    if path.stat().st_size == 0 and row.file_size:
        return "empty"
    # The stored hash belongs to the file the person sent. Every other copy has other bytes on purpose.
    sent = "sent_file_path" if row.sent_file_path else "original_file_path"
    if hashes and column == sent and not path.name.endswith(UNLOCKED_SUFFIX):
        report.hashes += 1
        if _sha256(path) != row.filehash:
            return "changed"
    return None


def check_restore(
    point: RecoveryPoint,
    workdir: Path,
    stored_workdir: Path,
    *,
    expected_documents: int | None = None,
    ids: set[int] | None = None,
    hashes: bool = True,
) -> RestoreReport:
    """Look at every record and every stored file and say whether both sides belong together.

    Args:
        point: The times of the two backups, taken from the backups themselves.
        workdir: The folder with the restored files.
        stored_workdir: The work directory of the original installation, as it appears in the database.
        expected_documents: The number of records at the time of the database backup, counted independently.
        ids: Check only these documents. Files without a record are not looked for then.
        hashes: Read every original and compare its checksum.
    """
    folder = workdir.resolve()
    report = RestoreReport()
    known: set[Path] = set()
    seen: set[int] = set()
    for row in _records(ids):
        report.documents += 1
        seen.add(row.id)
        stored = [(column, str(getattr(row, column))) for column in _PATHS if getattr(row, column)]
        if not stored:
            report.findings["without_path"].append(row.id)
        problems: set[str] = set()
        for column, value in stored:
            try:
                path = folder / Path(value).relative_to(stored_workdir)
            except ValueError:
                problems.add("outside")
                continue
            known.add(path)
            problem = _file_state(path, folder, row, column, report, hashes)
            if problem == "missing" and row.created_at and _utc(row.created_at) >= point.files_from:
                problem = "newer_than_files"
            if problem:
                problems.add(problem)
        for problem in problems:
            report.findings[problem].append(row.id)

    if ids is None:
        _find_files_without_record(folder, known, point, report)
        if expected_documents is not None and expected_documents != report.documents:
            report.findings["count_differs"].append(report.documents - expected_documents)
    else:
        report.findings["missing"].extend(sorted(ids - seen))
    if not report.files:
        report.findings["nothing_checked"].append(0)
    return report


def _find_files_without_record(folder: Path, known: set[Path], point: RecoveryPoint, report: RestoreReport) -> None:
    """Count stored files that no record names. They have no document id, so each one is noted as 0."""
    for name in _FOLDERS:
        for root, _dirs, files in os.walk(folder / name):
            for file_name in files:
                path = Path(root) / file_name
                if path in known:
                    continue
                changed = datetime.fromtimestamp(path.lstat().st_mtime, UTC)
                newer = changed >= point.database_at
                report.findings["newer_than_database" if newer else "without_record"].append(0)
