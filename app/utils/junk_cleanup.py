"""Remove machine-generated junk attachments that were already imported, with a full undo.

Matches documents by their original filename against the groups in
:data:`app.utils.junk_attachments.JUNK_GROUPS` (for example ``sophos-up2date`` for ``u2d-desc-*.txt``).

* Dry run by default: counts matches, dependent rows and disk files, and lists examples. Nothing changes.
* ``--apply`` first writes every affected database row (the document and all rows that point to it) to a gzip
  JSON-lines backup, then deletes the rows, moves the document's files from the workdir into a quarantine folder
  next to the backup, and removes the documents from Meilisearch and Qdrant.
* ``--revert BACKUP`` puts the rows back with their old ids, moves the files back and re-indexes Meilisearch.
* ``--purge BACKUP`` deletes the quarantine folder of a run once it is clear nothing needs to come back.

Documents under legal hold, or that a user shared, commented on or annotated, are never touched.
Copies already delivered to storage destinations (Dropbox, mail, ...) are not removed.

Run inside a DocuElevate container::

    python -m app.utils.junk_cleanup --group sophos-up2date            # dry run
    python -m app.utils.junk_cleanup --group sophos-up2date --apply
    python -m app.utils.junk_cleanup --revert /workdir/junk-cleanup/<run>/rows.jsonl.gz
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import logging
import os
import shutil
import sys
import uuid
from collections import Counter
from typing import Any

from sqlalchemy import Date, DateTime, MetaData, Table, inspect, select
from sqlalchemy.orm import Session

from app.utils.junk_attachments import JUNK_GROUPS, matches_any

logger = logging.getLogger(__name__)

#: Tables whose rows show that a person worked with a document. Such documents are skipped.
ENGAGEMENT_TABLES: tuple[str, ...] = ("file_shares", "shared_links", "document_comments", "document_annotations")
#: Path columns on ``files`` whose targets are moved to quarantine.
PATH_COLUMNS: tuple[str, ...] = (
    "local_filename",
    "original_file_path",
    "sent_file_path",
    "processed_file_path",
    "original_pdfa_path",
    "processed_pdfa_path",
    "scan_archive_path",
)
BACKUP_NAME = "rows.jsonl.gz"


def _workdir() -> str:
    from app.config import settings

    return os.path.realpath(settings.workdir)


def _table(db: Session, name: str) -> Table:
    return Table(name, MetaData(), autoload_with=db.connection())


def _child_tables(db: Session) -> list[str]:
    """Return every table (other than ``files``) with a ``file_id`` column, in a stable order."""
    inspector = inspect(db.connection())
    names = []
    for name in sorted(inspector.get_table_names()):
        if name == "files":
            continue
        if any(col["name"] == "file_id" for col in inspector.get_columns(name)):
            names.append(name)
    return names


def _chunks(items: list[int], size: int) -> list[list[int]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def find_candidates(
    db: Session, patterns: tuple[str, ...], integration_id: int | None = None
) -> tuple[list[int], Counter]:
    """Return the ids of matching documents that may be removed, and a counter of skip reasons."""
    files = _table(db, "files")
    query = select(files.c.id, files.c.original_filename, files.c.legal_hold)
    if integration_id is not None:
        query = query.where(files.c.source_integration_id == integration_id)
    matched: list[int] = []
    skipped: Counter = Counter()
    for file_id, filename, legal_hold in db.execute(query.order_by(files.c.id)):
        if not matches_any(filename, patterns):
            continue
        if legal_hold:
            skipped["legal_hold"] += 1
            continue
        matched.append(file_id)

    existing = set(inspect(db.connection()).get_table_names())
    engaged: set[int] = set()
    for name in ENGAGEMENT_TABLES:
        if name not in existing:
            continue
        table = _table(db, name)
        for chunk in _chunks(matched, 500):
            rows = db.execute(select(table.c.file_id).where(table.c.file_id.in_(chunk))).scalars()
            engaged.update(rows)
    if engaged:
        skipped["shared_or_commented"] = len(engaged)
    busy = _busy_ids(db, [file_id for file_id in matched if file_id not in engaged])
    if busy:
        skipped["processing_active"] = len(busy)
    return [file_id for file_id in matched if file_id not in engaged and file_id not in busy], skipped


#: A document whose processing log moved within this window is treated as still being processed.
ACTIVE_WINDOW = dt.timedelta(minutes=30)


def _busy_ids(db: Session, ids: list[int]) -> set[int]:
    """Return documents with a step in progress or recent processing activity; they are left alone."""
    existing = set(inspect(db.connection()).get_table_names())
    busy: set[int] = set()
    since = dt.datetime.now(dt.timezone.utc) - ACTIVE_WINDOW
    for chunk in _chunks(ids, 500):
        if "file_processing_steps" in existing:
            steps = _table(db, "file_processing_steps")
            busy.update(
                db.execute(
                    select(steps.c.file_id).where(steps.c.file_id.in_(chunk), steps.c.status == "in_progress")
                ).scalars()
            )
        if "processing_logs" in existing:
            logs = _table(db, "processing_logs")
            busy.update(
                db.execute(select(logs.c.file_id).where(logs.c.file_id.in_(chunk), logs.c.timestamp >= since)).scalars()
            )
    return busy


def _jsonable(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _row(row: Any) -> dict[str, Any]:
    return {key: _jsonable(value) for key, value in row._mapping.items()}


def _restore_types(table: Table, row: dict[str, Any]) -> dict[str, Any]:
    """Turn ISO strings back into date/datetime values for the target columns."""
    out = dict(row)
    for col in table.columns:
        value = out.get(col.name)
        if not isinstance(value, str):
            continue
        if isinstance(col.type, DateTime):
            out[col.name] = dt.datetime.fromisoformat(value)
        elif isinstance(col.type, Date):
            out[col.name] = dt.date.fromisoformat(value)
    return out


def _quarantine_target(quarantine_dir: str, path: str) -> str:
    return os.path.join(quarantine_dir, os.path.relpath(path, "/").replace(os.sep, "__"))


def _disk_paths(record: dict[str, Any], workdir: str) -> list[str]:
    """Return the existing files of a document that live inside the workdir (never outside it)."""
    paths = []
    for column in PATH_COLUMNS:
        value = record.get(column)
        if not value:
            continue
        real = os.path.realpath(value)
        if real.startswith(workdir + os.sep) and os.path.isfile(real) and real not in paths:
            paths.append(real)
    return paths


def summarize(db: Session, ids: list[int]) -> dict[str, Any]:
    """Count dependent rows, bytes and disk files for the candidate documents (read-only)."""
    files = _table(db, "files")
    workdir = _workdir()
    dependents: Counter = Counter()
    by_integration: Counter = Counter()
    disk_files = 0
    size = 0
    for chunk in _chunks(ids, 500):
        for row in db.execute(select(files).where(files.c.id.in_(chunk))):
            record = _row(row)
            by_integration[str(record.get("source_integration_id"))] += 1
            size += record.get("file_size") or 0
            disk_files += len(_disk_paths(record, workdir))
        for name in _child_tables(db):
            table = _table(db, name)
            count = db.query(table).filter(table.c.file_id.in_(chunk)).count()
            if count:
                dependents[name] += count
    return {
        "documents": len(ids),
        "bytes": size,
        "disk_files": disk_files,
        "by_source_integration": dict(by_integration),
        "dependent_rows": dict(sorted(dependents.items())),
    }


def apply(db: Session, ids: list[int], backup_root: str, batch_size: int = 200) -> dict[str, Any]:
    """Back up, then delete the documents; move their files to quarantine and drop them from search."""
    run_dir = os.path.join(
        backup_root, dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:6]
    )
    quarantine_dir = os.path.join(run_dir, "files")
    os.makedirs(quarantine_dir, exist_ok=True)
    backup_path = os.path.join(run_dir, BACKUP_NAME)
    workdir = _workdir()
    files = _table(db, "files")
    children = {name: _table(db, name) for name in _child_tables(db)}
    counts: Counter = Counter()

    with gzip.open(backup_path, "at", encoding="utf-8") as backup:
        for chunk in _chunks(ids, batch_size):
            records = [_row(r) for r in db.execute(select(files).where(files.c.id.in_(chunk)))]
            moves: list[tuple[str, str]] = []
            for record in records:
                backup.write(json.dumps({"table": "files", "row": record}) + "\n")
                for path in _disk_paths(record, workdir):
                    moves.append((path, _quarantine_target(quarantine_dir, path)))
            for name, table in children.items():
                for row in db.execute(select(table).where(table.c.file_id.in_(chunk))):
                    backup.write(json.dumps({"table": name, "row": _row(row)}) + "\n")
                    counts[name] += 1
                    if name == "document_versions" and row.path:
                        real = os.path.realpath(row.path)
                        known = {path for path, _target in moves}
                        if real.startswith(workdir + os.sep) and os.path.isfile(real) and real not in known:
                            moves.append((real, _quarantine_target(quarantine_dir, real)))
            duplicate_refs = db.execute(
                select(files.c.id, files.c.duplicate_of_id).where(
                    files.c.duplicate_of_id.in_(chunk), files.c.id.not_in(chunk)
                )
            ).all()
            for ref_id, target in duplicate_refs:
                backup.write(
                    json.dumps({"table": "files.duplicate_of_id", "row": {"id": ref_id, "value": target}}) + "\n"
                )
            for path, target in moves:
                backup.write(json.dumps({"table": "_moved_file", "row": {"from": path, "to": target}}) + "\n")
            backup.flush()
            # The rows must be on disk before they are deleted from the database.
            backup.buffer.flush()  # gzip sync flush: everything written so far is decodable
            backup.buffer.fileobj.flush()
            os.fsync(backup.buffer.fileobj.fileno())

            try:
                if duplicate_refs:
                    db.execute(
                        files.update()
                        .where(files.c.id.in_([ref for ref, _ in duplicate_refs]))
                        .values(duplicate_of_id=None)
                    )
                for table in children.values():
                    db.execute(table.delete().where(table.c.file_id.in_(chunk)))
                db.execute(files.delete().where(files.c.id.in_(chunk)))
                db.commit()
            except Exception:
                db.rollback()
                raise

            for path, target in moves:
                try:
                    shutil.move(path, target)
                    counts["files_moved"] += 1
                except OSError as exc:
                    logger.warning("Could not move %s to quarantine: %s", path, exc)
                    counts["files_move_failed"] += 1
            _drop_from_search(records)
            counts["documents"] += len(records)
            logger.info("Junk cleanup: removed %s documents so far", counts["documents"])

    return {"mode": "apply", "backup": backup_path, "counts": dict(counts)}


def _drop_from_search(records: list[dict[str, Any]]) -> None:
    """Remove documents from Meilisearch and Qdrant. Failures are logged; the index self-heals on reconcile."""
    try:
        from app.utils.meilisearch_client import get_meilisearch_client

        client = get_meilisearch_client()
        if client is not None:
            from app.config import settings

            client.get_index(settings.meilisearch_index_name).delete_documents([r["id"] for r in records])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Meilisearch delete failed for %s documents: %s", len(records), exc)
    try:
        from app.config import settings

        if settings.vector_index_enabled:
            from app.utils.vector_index import QdrantVectorIndex

            by_owner: dict[str | None, list[int]] = {}
            for record in records:
                by_owner.setdefault(record.get("owner_id"), []).append(record["id"])
            index = QdrantVectorIndex()
            for owner_id, document_ids in by_owner.items():
                index.delete_documents(document_ids, owner_id=owner_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Qdrant delete failed for %s documents: %s", len(records), exc)


def revert(db: Session, backup_path: str) -> dict[str, Any]:
    """Restore every row from a backup written by :func:`apply`, move files back and re-index Meilisearch."""
    rows: dict[str, list[dict[str, Any]]] = {}
    with gzip.open(backup_path, "rt", encoding="utf-8") as backup:
        for line in backup:
            entry = json.loads(line)
            rows.setdefault(entry["table"], []).append(entry["row"])

    files = _table(db, "files")
    existing = set(
        db.execute(select(files.c.id).where(files.c.id.in_([r["id"] for r in rows.get("files", [])]))).scalars()
    )
    counts: Counter = Counter()
    try:
        restore = [_restore_types(files, r) for r in rows.get("files", []) if r["id"] not in existing]
        for chunk in _chunks(list(range(len(restore))), 500):
            db.execute(files.insert(), [restore[i] for i in chunk])
        counts["documents"] = len(restore)
        counts["already_present"] = len(existing)
        restored_ids = {r["id"] for r in restore}
        for name, entries in rows.items():
            if name in ("files", "files.duplicate_of_id", "_moved_file"):
                continue
            table = _table(db, name)
            values = [_restore_types(table, r) for r in entries if r.get("file_id") in restored_ids]
            for chunk in _chunks(list(range(len(values))), 1000):
                db.execute(table.insert(), [values[i] for i in chunk])
            counts[name] = len(values)
        for ref in rows.get("files.duplicate_of_id", []):
            db.execute(files.update().where(files.c.id == ref["id"]).values(duplicate_of_id=ref["value"]))
        db.commit()
    except Exception:
        db.rollback()
        raise

    for move in rows.get("_moved_file", []):
        if os.path.exists(move["to"]) and not os.path.exists(move["from"]):
            os.makedirs(os.path.dirname(move["from"]), exist_ok=True)
            shutil.move(move["to"], move["from"])
            counts["files_restored"] += 1

    _reindex(db, sorted(restored_ids))
    return {"mode": "revert", "backup": backup_path, "counts": dict(counts)}


def _reindex(db: Session, ids: list[int]) -> None:
    """Put restored documents back into Meilisearch (best effort)."""
    if not ids:
        return
    try:
        from app.models import FileRecord
        from app.utils.meilisearch_client import index_documents

        for chunk in _chunks(ids, 200):
            batch = []
            for record in db.query(FileRecord).filter(FileRecord.id.in_(chunk)):
                try:
                    metadata = json.loads(record.ai_metadata) if record.ai_metadata else {}
                except (TypeError, ValueError):
                    metadata = {}
                batch.append((record, record.ocr_text or "", metadata if isinstance(metadata, dict) else {}))
            index_documents(batch)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Meilisearch re-index after revert failed: %s", exc)


def purge(backup_path: str) -> dict[str, Any]:
    """Delete the quarantined files of a run. The row backup stays so the run is still documented."""
    quarantine_dir = os.path.join(os.path.dirname(backup_path), "files")
    removed = len(os.listdir(quarantine_dir)) if os.path.isdir(quarantine_dir) else 0
    shutil.rmtree(quarantine_dir, ignore_errors=True)
    return {"mode": "purge", "files_removed": removed}


def run(
    db: Session,
    *,
    groups: list[str],
    integration_id: int | None = None,
    apply_changes: bool = False,
    backup_root: str | None = None,
    batch_size: int = 200,
    examples: int = 5,
) -> dict[str, Any]:
    """Dry-run or apply the cleanup for the given pattern groups."""
    patterns = tuple(p for group in groups for p in JUNK_GROUPS[group])
    ids, skipped = find_candidates(db, patterns, integration_id)
    files = _table(db, "files")
    sample = [
        {"id": r.id, "original_filename": r.original_filename}
        for r in db.execute(select(files.c.id, files.c.original_filename).where(files.c.id.in_(ids[:examples])))
    ]
    report: dict[str, Any] = {
        "mode": "dry-run",
        "groups": groups,
        "patterns": list(patterns),
        "skipped": dict(skipped),
        "examples": sample,
        **summarize(db, ids),
    }
    if apply_changes and ids:
        report.update(apply(db, ids, backup_root or os.path.join(_workdir(), "junk-cleanup"), batch_size))
    return report


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="Remove imported junk attachments (dry run by default).")
    parser.add_argument("--group", action="append", choices=sorted(JUNK_GROUPS), help="Pattern group (repeatable)")
    parser.add_argument("--integration-id", type=int, help="Only documents from this source integration")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Back up and remove the matches")
    mode.add_argument("--revert", metavar="BACKUP", help="Restore a run from its rows.jsonl.gz backup")
    mode.add_argument("--purge", metavar="BACKUP", help="Delete the quarantined files of a run")
    parser.add_argument("--backup-dir", help="Where runs are written (default: <workdir>/junk-cleanup)")
    parser.add_argument("--batch-size", type=int, default=200)
    args = parser.parse_args(argv)

    if args.purge:
        print(json.dumps(purge(args.purge), indent=2))
        return 0

    from app.config import settings
    from app.database import SessionLocal
    from app.utils.config_loader import reload_settings_from_db

    # Settings saved in the UI (API client ids, Meilisearch, Qdrant) live in the database, not the environment.
    reload_settings_from_db(settings)

    with SessionLocal() as db:
        if args.revert:
            result = revert(db, args.revert)
        else:
            result = run(
                db,
                groups=args.group or ["sophos-up2date"],
                integration_id=args.integration_id,
                apply_changes=args.apply,
                backup_root=args.backup_dir,
                batch_size=args.batch_size,
            )
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
