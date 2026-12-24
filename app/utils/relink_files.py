"""Relink old records to originals that are still in the work directory (#1780)."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import uuid
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.engine import Row
from sqlalchemy.orm import Query, Session

from app import database
from app.config import settings
from app.models import FileProcessingStep, FileRecord
from app.utils.file_operations import hash_file
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)

_PAGE_SIZE = 200


def _candidates(db: Session, owner: str) -> Query:
    return db.query(
        FileRecord.id,
        FileRecord.owner_id,
        FileRecord.original_filename,
        FileRecord.local_filename,
        FileRecord.filehash,
        FileRecord.file_size,
    ).filter(
        FileRecord.owner_id == owner,
        FileRecord.is_duplicate.is_(False),
        FileRecord.deleted_at.is_(None),
        FileRecord.superseded_by_id.is_(None),
        func.coalesce(FileRecord.original_file_path, "") == "",
        # Every empty file has the same hash, and there is nothing to read in it.
        FileRecord.file_size > 0,
    )


def _without_file(owner: str) -> Iterator[Row[Any]]:
    """Yield records whose stored path is gone, releasing the connection before touching the disk."""
    last_id = 0
    while True:
        with database.SessionLocal() as db:
            rows = (
                _candidates(db, owner).filter(FileRecord.id > last_id).order_by(FileRecord.id).limit(_PAGE_SIZE).all()
            )
        for row in rows:
            last_id = row.id
            # Also compare in Python for databases with case-insensitive string comparisons.
            if row.owner_id == owner and not (row.local_filename and Path(row.local_filename).is_file()):
                yield row
        if len(rows) < _PAGE_SIZE:
            return


def _regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _matches(path: Path, row: Row[Any]) -> bool:
    """Only an identical file counts: a later upload can have the same name."""
    try:
        return _regular_file(path) and path.stat().st_size == row.file_size and hash_file(path) == row.filehash
    except (OSError, ValueError):
        return False


class _Finder:
    """Look for an original by its name first and by size and hash second."""

    def __init__(self) -> None:
        self._root = Path(settings.workdir)
        self._by_size: dict[int, list[Path]] | None = None

    def _index(self) -> dict[int, list[Path]]:
        if self._by_size is None:
            self._by_size = defaultdict(list)
            for folder in (self._root, self._root / "tmp"):
                if not folder.is_dir():
                    continue
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_file(follow_symlinks=False):
                                self._by_size[entry.stat(follow_symlinks=False).st_size].append(Path(entry.path))
                        except OSError:  # A working copy can disappear while the folder is read.
                            continue
        return self._by_size

    def find(self, row: Row[Any]) -> Path | None:
        """Return the stored original of *row*, or None."""
        name = Path((row.original_filename or "").replace("\\", "/")).name
        if name and "\0" not in name and _matches(self._root / name, row):
            return self._root / name
        return next((path for path in self._index().get(row.file_size, []) if _matches(path, row)), None)


def archive_original(source: Path, row: Row[Any] | FileRecord) -> Path:
    """Copy *source* into the archive of originals and verify the copy."""
    folder = Path(settings.workdir) / "original"
    folder.mkdir(parents=True, exist_ok=True)
    suffix = Path(row.original_filename or "").suffix or source.suffix
    target = folder / f"{uuid.uuid4()}{suffix}"
    try:
        shutil.copyfile(source, target)
        if hash_file(target) != row.filehash:
            raise OSError("The copied original does not match")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def _link(source: Path, row: Row[Any], owner: str) -> tuple[Path, bool] | None:
    """Link one record. Returns the archived path and whether text is missing, or None if it changed meanwhile."""
    with database.SessionLocal() as db:
        record = _candidates(db, owner).with_entities(FileRecord).filter(FileRecord.id == row.id).one_or_none()
        busy = db.query(FileProcessingStep.id).filter(
            FileProcessingStep.file_id == row.id, FileProcessingStep.status == "in_progress"
        )
        if (
            record is None
            or record.filehash != row.filehash
            or busy.first()
            or not has_file_role(record, owner, db, minimum_role="owner")
        ):
            return None
    target = archive_original(source, row)
    linked = False
    try:
        with database.SessionLocal() as db:
            changed = (
                _candidates(db, owner)
                .with_entities(FileRecord)
                .filter(FileRecord.id == row.id, FileRecord.filehash == row.filehash)
                .update(
                    {
                        FileRecord.original_file_path: str(target),
                        FileRecord.local_filename: str(target),
                        FileRecord.delivery_suppressed: True,
                    },
                    synchronize_session=False,
                )
            )
            db.commit()
            linked = changed == 1
            if not linked:
                return None
            text = db.query(FileRecord.ocr_text).filter(FileRecord.id == row.id).scalar()
            return target, not (text or "").strip()
    finally:
        if not linked:
            target.unlink(missing_ok=True)


def _queue(path: Path, row: Row[Any], owner: str) -> bool:
    """Queue text and metadata with the low priority and the per-account limit of bulk work."""
    from app.tasks.process_document import process_document

    account = hashlib.sha256(owner.encode(), usedforsecurity=False).hexdigest()
    try:
        process_document.apply_async(
            args=(str(path),),
            kwargs={"original_filename": row.original_filename, "file_id": row.id, "owner_id": owner},
            priority=9,
            headers={"bulk_upload": True, "work_list_owner": account},
        )
    except Exception as exc:
        logger.warning("Could not queue relinked file_id=%s: %s", row.id, type(exc).__name__)
        return False
    return True


def relink(owner: str, *, limit: int = 0, process: bool = False) -> dict[str, list[int]]:
    """Report records without a file and relink up to *limit* of them.

    Args:
        owner: Account whose records are checked.
        limit: Number of records to relink. 0 is a dry run that changes nothing.
        process: Also queue relinked records without text. They are not delivered again.

    Returns:
        File IDs by result: ``matched``, ``not_found``, ``relinked``, ``queued`` and ``not_queued``.
    """
    report: dict[str, list[int]] = {key: [] for key in ("matched", "not_found", "relinked", "queued", "not_queued")}
    finder = _Finder()
    for row in _without_file(owner):
        source = finder.find(row)
        if source is None:
            report["not_found"].append(row.id)
            continue
        report["matched"].append(row.id)
        if len(report["relinked"]) >= limit:
            continue
        linked = _link(source, row, owner)
        if linked is None:
            continue
        report["relinked"].append(row.id)
        path, needs_text = linked
        if process and needs_text:
            report["queued" if _queue(path, row, owner) else "not_queued"].append(row.id)
        if len(report["relinked"]) >= limit:
            # Enough for this slice. Only a dry run reads the whole inventory.
            break
    return report
