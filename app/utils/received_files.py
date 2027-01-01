"""Received files in the work directory, which are of no use once the document has its own original (#2170).

An upload, a watch folder or a mail puts its file into ``WORKDIR`` for the worker. The worker copies it to
``original/``, and only that copy belongs to the document and goes when the document is deleted for good. So the
received file is removed as soon as the original with the same checksum is in place. :func:`leftovers` finds the files
that earlier versions left behind.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, ProcessingLog
from app.utils.file_operations import hash_file
from app.utils.trash import FILE_COLUMNS, with_trashed

logger = logging.getLogger(__name__)

#: A younger file can still be waiting for a worker.
MIN_AGE_SECONDS = 7 * 24 * 3600
#: Names per query, which keeps the number of SQL parameters low.
_BATCH = 400
#: Entries of the processing log per query.
_LOG_WINDOW = 50_000

#: The names of the steps and messages of ``process_document`` and ``convert_to_pdf`` in the processing log.
_STARTED = ("process_document", "Processing file: ")
_CONVERSION = ("convert_to_pdf", "Converting file: ")
_CONVERTED = "Converted to PDF: "
_RECORD_CREATED = "create_file_record"

#: Endings of documents. The state files of the intake jobs (``.json``) lie in the same folder and are never touched.
_NOT_DOCUMENTS = {"", ".json", ".py", ".db", ".lock", ".log", ".part", ".tmp", ".sqlite", ".sqlite3"}


def is_staged(path: str | Path) -> bool:
    """Whether *path* is a regular file in one of the folders where files only wait for the worker.

    Watch folders and the folders of bulk uploads and mail are not among them: what lies there belongs to somebody.
    """
    path = Path(path)
    root = Path(settings.workdir).resolve()
    if path.is_symlink() or not path.is_file():
        return False
    folder = path.resolve().parent
    if folder in (root, root / "uploads", root / "tmp" / "merged"):
        return True
    return folder.parent == root / "tmp" and re.fullmatch(r"split-\d+(-\d+)?", folder.name) is not None


def same_content(path: str | Path, kept: str | None) -> bool:
    """Whether *kept* is another file with exactly the bytes of *path*."""
    if not kept:
        return False
    try:
        if os.path.samefile(path, kept) or os.path.getsize(path) != os.path.getsize(kept):
            return False
        return hash_file(path) == hash_file(kept)
    except OSError:
        return False


def _remove(path: str | Path) -> bool:
    try:
        os.remove(path)
    except OSError as exc:
        logger.warning("Could not remove a received file: %s", type(exc).__name__)
        return False
    return True


def release(received: str, record: FileRecord, sent_file: str | None = None) -> None:
    """Remove *received* when *record* keeps the same bytes as its original. Anything else stays where it is.

    *sent_file* is what *received* was converted from. When the record keeps that one, neither file is needed.
    """
    if sent_file and is_staged(sent_file) and same_content(sent_file, record.sent_file_path):
        _remove(sent_file)
        if is_staged(received):
            _remove(received)
    elif is_staged(received) and same_content(received, record.original_file_path):
        _remove(received)


def _old_files(now: float) -> dict[Path, int]:
    """Documents directly in the work directory and its ``uploads`` folder that no worker waits for, with their size."""
    root = Path(settings.workdir).resolve()
    found: dict[Path, int] = {}
    for folder in (root, root / "uploads"):
        if not folder.is_dir():
            continue
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith(".") or os.path.splitext(entry.name)[1].lower() in _NOT_DOCUMENTS:
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        facts = entry.stat(follow_symlinks=False)
                        if now - max(facts.st_mtime, facts.st_ctime) >= MIN_AGE_SECONDS:
                            found[Path(entry.path)] = facts.st_size
                except OSError:  # a file can go while the folder is read
                    continue
    return found


def _batches(items: Iterable[str]) -> Iterator[list[str]]:
    values = list(items)
    for start in range(0, len(values), _BATCH):
        yield values[start : start + _BATCH]


def _spellings(path: Path) -> set[str]:
    """Every way the database may name *path*."""
    return {str(path), path.name, str(Path(settings.workdir) / path.relative_to(Path(settings.workdir).resolve()))}


def _named(db: Session, paths: Iterable[Path]) -> set[Path]:
    """Files that a document names as one of its own, documents in the trash included."""
    by_name = {name: path for path in paths for name in _spellings(path)}
    named: set[Path] = set()
    for names in _batches(by_name):
        rows = with_trashed(db.query(*FILE_COLUMNS)).filter(or_(*(column.in_(names) for column in FILE_COLUMNS)))
        named.update(by_name[value] for row in rows for value in row if value in by_name)
    return named


def _kept_copies(db: Session, sizes: set[int]) -> dict[int, list[Path]]:
    """Originals and sent files that documents keep in ``original/``, by size, for the *sizes* in question."""
    folder = Path(settings.workdir).resolve() / "original"
    by_size: dict[int, list[Path]] = defaultdict(list)
    if not folder.is_dir():
        return by_size
    found: dict[str, tuple[int, Path]] = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_file(follow_symlinks=False):
                size = entry.stat(follow_symlinks=False).st_size
                if size in sizes:
                    for name in (entry.path, str(Path(settings.workdir) / "original" / entry.name)):
                        found[name] = (size, Path(entry.path))
    kept: dict[Path, int] = {}
    columns = (FileRecord.original_file_path, FileRecord.sent_file_path)
    for names in _batches(found):
        for row in with_trashed(db.query(*columns)).filter(or_(*(column.in_(names) for column in columns))):
            kept.update({found[value][1]: found[value][0] for value in row if value in found})
    for path, size in kept.items():
        by_size[size].append(path)
    return by_size


def _log_entries(db: Session) -> Iterator[tuple[str, str, str]]:
    """Step, task and message of every conversion and every start in the processing log.

    The message has no index and the log can have millions of rows, so it is read once, in short queries by id.
    """
    last = db.query(func.max(ProcessingLog.id)).scalar() or 0
    for start in range(0, last + 1, _LOG_WINDOW):
        yield from db.query(ProcessingLog.step_name, ProcessingLog.task_id, ProcessingLog.message).filter(
            ProcessingLog.id >= start,
            ProcessingLog.id < start + _LOG_WINDOW,
            ProcessingLog.step_name.in_((_STARTED[0], _CONVERSION[0])),
            ProcessingLog.task_id.isnot(None),
            ProcessingLog.message.isnot(None),
        )


def _tasks(db: Session, paths: Iterable[Path]) -> dict[Path, set[str]]:
    """The tasks that worked on each file, or on the PDF that was made from it."""
    started: dict[str, set[str]] = defaultdict(set)
    conversions: dict[str, set[str]] = defaultdict(set)
    converted: dict[str, str] = {}
    for step, task_id, message in _log_entries(db):
        if step == _STARTED[0]:
            if message.startswith(_STARTED[1]):
                started[message.removeprefix(_STARTED[1])].add(task_id)
        elif message.startswith(_CONVERSION[1]):
            conversions[message.removeprefix(_CONVERSION[1])].add(task_id)
        elif message.startswith(_CONVERTED):
            converted[task_id] = message.removeprefix(_CONVERTED)
    return {
        path: {
            task_id
            # A photo or an Office file was converted first: the PDF was the input of the next task.
            for source in [path, *(path.with_name(converted[t]) for t in conversions[path.name] if t in converted)]
            for name in _spellings(source)
            for task_id in started.get(name, ())
        }
        for path in paths
    }


def _gone(db: Session, paths: Iterable[Path]) -> set[Path]:
    """Files whose document was deleted for good.

    The log keeps the entry "record created" and loses only its link to the document. A file counts only when every
    record ever made from it is gone, and when no document has the same checksum.
    """
    gone: set[Path] = set()
    for path, task_ids in _tasks(db, paths).items():
        entries = [
            row
            for batch in _batches(task_ids)
            for row in db.query(ProcessingLog.file_id, ProcessingLog.status).filter(
                ProcessingLog.task_id.in_(batch), ProcessingLog.step_name == _RECORD_CREATED
            )
        ]
        # Only "success" proves that there was a record: the entry before it never has a link.
        if any(status == "success" for _, status in entries) and not any(file_id for file_id, _ in entries):
            digest = hash_file(path)
            if with_trashed(db.query(FileRecord.id)).filter(FileRecord.filehash == digest).first() is None:
                gone.add(path)
    return gone


def leftovers(db: Session, *, apply: bool = False, now: float | None = None) -> dict[str, dict[str, int]]:
    """Count the received files that earlier versions left behind, and remove the useless ones with *apply*.

    * ``kept``: a document keeps the same bytes as its original. Removed with *apply*.
    * ``gone``: the document was deleted for good, this is the forgotten copy. Removed with *apply*.
    * ``unknown``: neither is certain, for example when it is the only copy of a photo. Always stays.

    Returns number and bytes for each of them and for ``removed``.
    """
    files = _old_files(time.time() if now is None else now)
    for path in _named(db, files):
        del files[path]
    copies = _kept_copies(db, set(files.values()))
    db.commit()  # comparing takes long on network storage and needs no open transaction
    groups: dict[str, list[Path]] = {"kept": [], "gone": [], "unknown": []}
    rest: list[Path] = []
    for path, size in files.items():
        kept = any(same_content(path, str(copy)) for copy in copies.get(size, ()))
        (groups["kept"] if kept else rest).append(path)
    gone = _gone(db, rest)
    for path in rest:
        groups["gone" if path in gone else "unknown"].append(path)
    removed = [path for name in ("kept", "gone") for path in groups[name] if apply and _remove(path)]
    return {
        name: {"files": len(paths), "bytes": sum(files[path] for path in paths)}
        for name, paths in {**groups, "removed": removed}.items()
    }
