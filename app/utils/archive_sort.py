"""Sort an unsorted archive as copies (#1610).

An archive that was imported from Dropbox (``DropboxImportObject`` rows of one integration) is sorted into the
recommended tree of #1617: every processed document already carries its ``ablage`` place, so the target folder is
``default_tree.path_for_record``. Documents without a place go to "Noch nicht zugeordnet".

The flow is safe by design:

* ``proposal`` is read-only: the folder tree with counts and three examples, plus samples with their reason. It can
  be limited to a slice (the newest *days* by document date, intake date as fallback).
* ``plan_rows`` is the dry run: one row per source file, "source path -> target path", every file exactly once and
  no two files on the same target.
* ``start_run`` stores that plan as a run; the Celery task copies file by file with Dropbox's server-side copy into
  ``/DocuElevate sortiert``. Originals are never moved, renamed or deleted, existing targets are never overwritten,
  and a stopped run continues where it stopped. Starting needs the ``archive_sort_enabled`` switch (off by default).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import posixpath
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.models import (
    ArchiveSortItem,
    ArchiveSortRun,
    DropboxImportObject,
    FileRecord,
    ProcessingLog,
    UserIntegration,
)
from app.utils import default_tree
from app.utils.filename_utils import sanitize_filename

logger = logging.getLogger(__name__)

SORT_ROOT = "/DocuElevate sortiert"
UNASSIGNED = {"de": "Noch nicht zugeordnet", "en": "Not yet assigned"}
DEFAULT_SLICE_DAYS = 90
SAMPLE_SIZE = 20
EXAMPLES_PER_FOLDER = 3
#: Reasons shown for a sample (translated in the page).
REASON_PLACED = "placed"
REASON_NO_PLACE = "no_place"
REASON_NOT_PROCESSED = "not_processed"


@dataclass
class Entry:
    """One archive file and where its copy would go."""

    source_path: str
    file_id: int | None
    title: str
    folder: str
    reason: str
    when: dt.date | None


def owner_locale(owner_id: str) -> str | None:
    """The person's language, as used for the recommended tree's folder names."""
    return default_tree._owner_locale(owner_id)


def _lang(locale: str | None) -> str:
    return "de" if (locale or "de").lower().startswith("de") else "en"


def dropbox_sources(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """The person's integrations that imported files from Dropbox, with the number of files."""
    rows = []
    for integration in (
        db.query(UserIntegration).filter(UserIntegration.owner_id == owner_id).order_by(UserIntegration.id).all()
    ):
        count = (
            db.query(DropboxImportObject)
            .filter(DropboxImportObject.integration_id == integration.id, DropboxImportObject.state != "failed")
            .count()
        )
        if count:
            rows.append({"integration_id": integration.id, "name": integration.name or "Dropbox", "files": count})
    return rows


def integration_of(db: Session, owner_id: str, integration_id: int) -> UserIntegration | None:
    """The integration if it is the person's own and imported files from Dropbox, else None."""
    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if integration is None:
        return None
    imported = db.query(DropboxImportObject.id).filter(DropboxImportObject.integration_id == integration.id).first()
    return integration if imported else None


def _file_ids(db: Session, task_ids: list[str]) -> dict[str, int]:
    """Map the import task ids to the documents they created (newest log entry wins)."""
    found: dict[str, int] = {}
    for start in range(0, len(task_ids), 500):
        chunk = task_ids[start : start + 500]
        for task_id, file_id in (
            db.query(ProcessingLog.task_id, ProcessingLog.file_id)
            .filter(ProcessingLog.task_id.in_(chunk), ProcessingLog.file_id.isnot(None))
            .order_by(ProcessingLog.timestamp, ProcessingLog.id)
            .all()
        ):
            found[task_id] = int(file_id)
    return found


def _metadata(record: FileRecord | None) -> dict[str, Any] | None:
    if record is None or not record.ai_metadata:
        return None
    try:
        data = json.loads(record.ai_metadata)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def entries(
    db: Session,
    owner_id: str,
    integration_id: int,
    *,
    days: int | None = None,
    today: dt.date | None = None,
    locale: str | None = None,
) -> list[Entry]:
    """All files of the person's imported archive (or the newest *days*), each with its target folder."""
    if integration_of(db, owner_id, integration_id) is None:
        return []
    lang = _lang(locale)
    imported = (
        db.query(DropboxImportObject)
        .filter(DropboxImportObject.integration_id == integration_id, DropboxImportObject.state != "failed")
        .order_by(DropboxImportObject.remote_path, DropboxImportObject.id)
        .all()
    )
    file_ids = _file_ids(db, [str(row.task_id) for row in imported if row.task_id])
    records = {
        record.id: record
        for record in db.query(FileRecord)
        .filter(FileRecord.id.in_(set(file_ids.values())), FileRecord.owner_id == owner_id)
        .all()
    }
    cutoff = (today or dt.date.today()) - dt.timedelta(days=days) if days else None
    seen: set[str] = set()
    result: list[Entry] = []
    for row in imported:
        source = row.remote_path
        if not source or source.lower() in seen:
            continue
        seen.add(source.lower())
        record = records.get(file_ids.get(row.task_id or "", -1))
        metadata = _metadata(record)
        when = default_tree.document_date(metadata) if metadata else None
        if when is None and record is not None and record.created_at:
            when = record.created_at.date()
        if cutoff and (when is None or when < cutoff):
            continue
        folder = default_tree.path_for(metadata, lang) if metadata else None
        if record is None or metadata is None:
            reason = REASON_NOT_PROCESSED
        elif folder:
            reason = REASON_PLACED
        else:
            reason = REASON_NO_PLACE
        title = str((metadata or {}).get("title") or posixpath.basename(source))
        result.append(
            Entry(
                source_path=source,
                file_id=record.id if record is not None else None,
                title=title,
                folder=folder or UNASSIGNED[lang],
                reason=reason,
                when=when,
            )
        )
    return result


def proposal(items: list[Entry]) -> dict[str, Any]:
    """The tree preview: folders with counts and examples, and up to ``SAMPLE_SIZE`` samples spread over the list."""
    folders: dict[str, list[Entry]] = defaultdict(list)
    for item in items:
        folders[item.folder].append(item)
    tree = [
        {
            "folder": folder,
            "count": len(group),
            "examples": [entry.title for entry in group[:EXAMPLES_PER_FOLDER]],
        }
        for folder, group in sorted(folders.items())
    ]
    step = max(1, len(items) // SAMPLE_SIZE) if items else 1
    samples = [
        {
            "title": entry.title,
            "source_path": entry.source_path,
            "folder": entry.folder,
            "reason": entry.reason,
            "file_id": entry.file_id,
        }
        for entry in items[::step][:SAMPLE_SIZE]
    ]
    return {"total": len(items), "folders": tree, "samples": samples}


def _unique(target: str, taken: set[str]) -> str:
    """``target`` or ``name (2).ext`` … so that no two files share a target (case-insensitive like Dropbox)."""
    if target.lower() not in taken:
        return target
    stem, ext = posixpath.splitext(target)
    number = 2
    while f"{stem} ({number}){ext}".lower() in taken:
        number += 1
    return f"{stem} ({number}){ext}"


def plan_rows(items: list[Entry]) -> list[dict[str, Any]]:
    """The dry run: one row per source file with its target path under ``SORT_ROOT``."""
    taken: set[str] = set()
    rows = []
    for item in items:
        name = sanitize_filename(posixpath.basename(item.source_path)) or "document"
        target = _unique(f"{SORT_ROOT}/{item.folder}/{name}", taken)
        taken.add(target.lower())
        rows.append({"source_path": item.source_path, "target_path": target, "file_id": item.file_id})
    return rows


def plan_csv(rows: list[dict[str, Any]]) -> str:
    """The dry run as CSV (semicolon separated, for spreadsheet programs)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["source_path", "target_path"])
    for row in rows:
        writer.writerow([_cell(row["source_path"]), _cell(row["target_path"])])
    return buffer.getvalue()


def _cell(value: str) -> str:
    """Keep spreadsheet programs from running a path as a formula."""
    return f"'{value}" if value[:1] in ("=", "+", "-", "@") else value


def start_run(
    db: Session, owner_id: str, integration_id: int, rows: list[dict[str, Any]], days: int | None
) -> ArchiveSortRun:
    """Store the plan as a run with one pending item per file."""
    run = ArchiveSortRun(owner_id=owner_id, integration_id=integration_id, days=days, state="queued", total=len(rows))
    db.add(run)
    db.flush()
    db.add_all(
        ArchiveSortItem(
            run_id=run.id,
            file_id=row["file_id"],
            source_path=row["source_path"],
            target_path=row["target_path"],
            state="pending",
        )
        for row in rows
    )
    db.commit()
    return run


def run_of(db: Session, owner_id: str, run_id: int) -> ArchiveSortRun | None:
    """The run if it belongs to the person."""
    return db.query(ArchiveSortRun).filter(ArchiveSortRun.id == run_id, ArchiveSortRun.owner_id == owner_id).first()


def run_state(db: Session, run: ArchiveSortRun) -> dict[str, Any]:
    """Status of a run with counts per item state and the first failures."""
    counts: dict[str, int] = defaultdict(int)
    for (state,) in db.query(ArchiveSortItem.state).filter(ArchiveSortItem.run_id == run.id).all():
        counts[state] += 1
    failed = (
        db.query(ArchiveSortItem)
        .filter(ArchiveSortItem.run_id == run.id, ArchiveSortItem.state == "failed")
        .order_by(ArchiveSortItem.id)
        .limit(20)
        .all()
    )
    return {
        "id": run.id,
        "state": run.state,
        "total": run.total,
        "days": run.days,
        "counts": dict(counts),
        "failed": [{"source_path": item.source_path, "error": item.error or ""} for item in failed],
        "root": SORT_ROOT,
    }


def copy_pending(db: Session, run: ArchiveSortRun, client: Any, batch: int = 200) -> int:
    """Copy up to *batch* pending items with Dropbox's server-side copy; return how many are still pending.

    ``files_copy_v2`` leaves the original where it is. ``autorename`` is off, so an existing target is never
    overwritten: that item is marked ``exists``.
    """
    from dropbox.exceptions import ApiError

    items = (
        db.query(ArchiveSortItem)
        .filter(ArchiveSortItem.run_id == run.id, ArchiveSortItem.state == "pending")
        .order_by(ArchiveSortItem.id)
        .limit(batch)
        .all()
    )
    for item in items:
        try:
            client.files_copy_v2(item.source_path, item.target_path, autorename=False)
            item.state = "copied"
        except ApiError as exc:
            if _target_exists(exc):
                item.state = "exists"
            else:
                item.state = "failed"
                item.error = type(exc).__name__
                logger.warning("Archive sort copy failed for run %s item %s", run.id, item.id)
        db.commit()
    remaining = (
        db.query(ArchiveSortItem).filter(ArchiveSortItem.run_id == run.id, ArchiveSortItem.state == "pending").count()
    )
    return remaining


def _target_exists(exc: Any) -> bool:
    """Dropbox reports an existing target as a ``to`` write conflict."""
    error = getattr(exc, "error", None)
    try:
        return bool(error.is_to() and error.get_to().is_conflict())
    except Exception:  # noqa: BLE001 - any other shape is a plain failure
        return False
