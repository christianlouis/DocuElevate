"""Every version of a document's file, and where its pages came from (#2082).

The received file never changes. Whatever is made from it is a new version: the file that gets published is kept a
second time under ``<workdir>/versions/<file id>/``, as a hard link, so it takes no extra space while both are the
same. The working path and the names at the destinations stay as they are, and replacing the working file (always with
``os.replace``, never by writing into it) leaves the kept one alone.

Rows are only added. They go when the document is deleted for good or with the account of its owner.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import exists, update
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    DocumentMergeProposal,
    DocumentSource,
    DocumentSplitProposal,
    DocumentVersion,
    FileRecord,
    ProcessingLog,
)
from app.utils.file_operations import hash_file
from app.utils.page_turns import PageEdits, stored_edits
from app.utils.split_edit import load_data, written_letters
from app.utils.text_corrections import Correction, stored_corrections
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)

FOLDER = "versions"
RECEIVED, PROCESSED, EDITED = "received", "processed", "edited"
PERSON, MACHINE = "person", "machine"
#: The file was there already when its row was written: made before versions were kept.
UNRECORDED = {"step": "unrecorded", "by": MACHINE}
#: Stands for a person whose account was deleted; an empty ``made_by`` means the machine.
DELETED_PERSON = "deleted"
#: Successful processing steps that change the file, and what they are called in a version.
_LOGGED_STEPS = {
    "repair_pdf": "repair",
    "rotate_pdf_pages": "turn",
    "embed_text_layer": "text",
    "modify_pdf": "details",
    "archive_pdf": "pdfa",
}
_PAGE_SIZE = 200


def folder_of(file_id: int) -> Path:
    """Folder that keeps the files of one document's versions."""
    return Path(settings.workdir).resolve() / FOLDER / str(int(file_id))


def stored_file(name: str | None) -> Path | None:
    """Return a regular file inside the working folder, or None."""
    if not name:
        return None
    root = Path(settings.workdir).resolve()
    path = Path(name) if Path(name).is_absolute() else root / name
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
        return None
    return path


def versions_of(db: Session, file_id: int) -> list[DocumentVersion]:
    """All versions of a document, oldest first. The caller has checked who may see the document."""
    return db.query(DocumentVersion).filter_by(file_id=file_id).order_by(DocumentVersion.number).all()


def visible_versions(db: Session, file_id: int, user_id: str | None) -> list[DocumentVersion]:
    """The versions of a document for *user_id*; none when that person may not see the document."""
    record = db.query(FileRecord).filter_by(id=file_id).first()
    if record is None or not has_file_role(record, user_id, db):
        return []
    return versions_of(db, file_id)


def _locked_versions(db: Session, record: FileRecord) -> list[DocumentVersion]:
    """Hold the document until the caller commits, so two workers never give out the same number.

    Rows that only point to the document, such as the progress log, can still be written meanwhile (key_share).
    """
    db.flush()
    db.query(FileRecord.id).filter_by(id=record.id).with_for_update(key_share=True).first()
    return versions_of(db, int(record.id))


def _keep_file(source: Path, file_id: int, number: int, digest: str, *, copy: bool) -> Path:
    """Keep *source* under a name of its own. Raises OSError when that is not possible."""
    folder = folder_of(file_id)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{number}-{digest[:12]}{source.suffix.lower()}"
    # Only left over from an attempt whose row was never stored.
    target.unlink(missing_ok=True)
    try:
        os.link(source, target)
        return target
    except OSError:
        if not copy:
            raise
    # Some network volumes have no hard links.
    descriptor, name = tempfile.mkstemp(dir=folder, suffix=".part")
    os.close(descriptor)
    try:
        shutil.copy2(source, name)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    return target


def _add_row(
    db: Session,
    record: FileRecord,
    number: int,
    path: Path | None,
    digest: str,
    steps: list[dict[str, Any]],
    *,
    kind: str,
    name: str,
    made_from: int | None = None,
    made_by: str | None = None,
    reason: str | None = None,
) -> DocumentVersion:
    row = DocumentVersion(
        file_id=record.id,
        number=number,
        kind=kind,
        path=str(path) if path else None,
        sha256=digest,
        size_bytes=path.stat().st_size if path else None,
        media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
        made_from=made_from,
        steps=json.dumps(steps, ensure_ascii=False),
        program=settings.version[:40],
        made_by=made_by,
        reason=reason,
        created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    db.flush()
    return row


def keep_received(db: Session, record: FileRecord) -> None:
    """Write number 0 once: the file as it came in. The caller commits."""
    from app.utils.pdf_unlock import UNLOCKED_SUFFIX

    original = stored_file(record.original_file_path)
    if original is None:
        return
    known = _locked_versions(db, record)
    if any(row.number == 0 for row in known):
        return
    name = record.original_filename or original.name
    digest = hash_file(str(original))
    if original.name.endswith(UNLOCKED_SUFFIX):
        # The protected file it came from is gone. Its checksum was kept for finding duplicates.
        _add_row(db, record, 0, None, str(record.filehash), [UNRECORDED], kind=RECEIVED, name=name)
        number = max((int(row.number) for row in known), default=0) + 1
        steps = [{"step": "unlock", "by": MACHINE}, UNRECORDED]
        _add_row(db, record, number, original, digest, steps, kind=PROCESSED, name=original.name, made_from=0)
        return
    if record.sent_file_path:
        steps = [{"step": "convert", "by": MACHINE}]
    else:
        steps = [] if digest == record.filehash else [UNRECORDED]
    _add_row(db, record, 0, original, digest, steps, kind=RECEIVED, name=name)


def keep_present(db: Session, record: FileRecord, *, copy: bool = True, turned: bool = True) -> None:
    """Make sure that the files as they are now have their rows. Call it before one of them is replaced.

    This is how a document from before the table gets its first rows. The caller commits.

    Args:
        copy: Copy the file when the storage has no hard links; otherwise this raises OSError.
        turned: The present file already has the changes in ``page_turns``, not only the one that comes next.
    """
    keep_received(db, record)
    present = stored_file(record.processed_file_path)
    if present is not None:
        edits = stored_edits(record) if turned else None
        chosen = [_chosen_step(edits)] if edits is not None else []
        add(db, record, present, [UNRECORDED, *chosen], copy=copy)


def add(
    db: Session,
    record: FileRecord,
    source: str | Path,
    steps: list[dict[str, Any]],
    *,
    edited: bool = False,
    made_by: str | None = None,
    reason: str | None = None,
    from_latest: bool = False,
    made_from: int | None = None,
    in_place: bool = False,
    copy: bool = True,
) -> DocumentVersion | None:
    """Add *source* as the next version, unless it has the same bytes as the latest one. The caller commits.

    Args:
        edited: A person asked for the change, *made_by* if it is known who.
        from_latest: It was made from the version before it, not from the original.
        made_from: Number of the version it was made from, when it is neither of these two.
        in_place: *source* already has a name that nothing writes to again.
        copy: Copy the file when the storage has no hard links; otherwise this raises OSError.
    """
    path = Path(source)
    known = _locked_versions(db, record)
    digest = hash_file(str(path))
    if known and known[-1].sha256 == digest:
        return None
    number = (int(known[-1].number) if known else 0) + 1
    if known and made_from is None:
        original = next((int(row.number) for row in known if row.path and row.path == record.original_file_path), 0)
        made_from = int(known[-1].number) if from_latest else original
    kept = path if in_place else _keep_file(path, int(record.id), number, digest, copy=copy)
    kind = EDITED if edited else PROCESSED
    return _add_row(
        db,
        record,
        number,
        kept,
        digest,
        steps,
        kind=kind,
        name=path.name,
        made_from=made_from,
        made_by=made_by,
        reason=reason,
    )


# --- what was done --------------------------------------------------------------------------------------------------


def _pages(indices: Any) -> list[int]:
    return [int(index) + 1 for index in indices or []]


def _machine_steps(db: Session, file_id: int) -> list[dict[str, Any]]:
    """What the last processing run did to the file on its own, read from its log."""
    logs = db.query(ProcessingLog).filter(ProcessingLog.file_id == file_id)
    start = logs.filter(ProcessingLog.step_name == "copy_file").order_by(ProcessingLog.id.desc()).first()
    if start is not None:
        logs = logs.filter(ProcessingLog.id > start.id)
    names = [*_LOGGED_STEPS, "clean_scan"]
    logs = logs.filter(ProcessingLog.status == "success", ProcessingLog.step_name.in_(names))
    steps: list[dict[str, Any]] = []
    for log in logs.order_by(ProcessingLog.id):
        found: list[dict[str, Any]]
        if log.step_name != "clean_scan":
            found = [{"step": _LOGGED_STEPS[str(log.step_name)]}]
        else:
            try:
                detail = json.loads(log.detail or "{}")
            except ValueError:
                detail = {}
            found = []
            if detail.get("rotated"):
                found.append({"step": "turn", "pages": _pages(detail["rotated"])})
            if detail.get("deskewed"):
                found.append({"step": "straighten"})
            if detail.get("cropped"):
                found.append({"step": "crop", "pages": _pages(detail["cropped"])})
        steps.extend(one | {"by": MACHINE} for one in found if one | {"by": MACHINE} not in steps)
    return steps


def _chosen_step(edits: PageEdits) -> dict[str, Any]:
    """What a person did to the pages. The angles alone keep the shape they had before there were other changes."""
    data = edits.to_data()
    return (
        {"step": "turn", "angles": data, "by": PERSON} if edits.only_turned else {**data, "step": "pages", "by": PERSON}
    )


def chosen_edits(rows: list[DocumentVersion], number: int | None) -> PageEdits | None:
    """How a person chose the pages of version *number* to stand, also when that came with an earlier version."""
    by_number = {int(row.number): row for row in rows}
    while number is not None and (row := by_number.get(number)) is not None:
        for step in json.loads(str(row.steps)):
            if step.get("step") in ("turn", "pages") and step.get("by") == PERSON:
                return PageEdits.from_data(step["angles"] if step["step"] == "turn" else step)
        # A version is only ever made from an earlier one, so this ends.
        number = int(row.made_from) if row.made_from is not None and row.made_from < number else None
    return None


def _counts(correction: Correction) -> bool:
    return not correction.lost and correction.old != correction.new


def text_step(corrections: list[Correction]) -> dict[str, Any]:
    """The lines a person corrected in the recognized text, all of them up to this version."""
    lines = [correction.plain.to_data() for correction in corrections if _counts(correction)]
    return {"step": "text", "lines": lines, "by": PERSON}


def chosen_corrections(rows: list[DocumentVersion], number: int | None) -> list[Correction]:
    """The lines corrected in version *number*, also when that came with an earlier version."""
    by_number = {int(row.number): row for row in rows}
    while number is not None and (row := by_number.get(number)) is not None:
        for step in json.loads(str(row.steps)):
            if step.get("step") == "text" and step.get("by") == PERSON:
                return [Correction.from_data(line) for line in step["lines"]]
        number = int(row.made_from) if row.made_from is not None and row.made_from < number else None
    return []


def add_processed(db: Session, record: FileRecord, path: str | Path) -> DocumentVersion | None:
    """Add the file that a processing run has just published. The caller commits."""
    steps = _machine_steps(db, int(record.id))
    edits = stored_edits(record)
    edited = False
    if edits is not None:
        steps.insert(0, _chosen_step(edits))
        known = versions_of(db, int(record.id))
        # Otherwise this is a later run, which only repeats what the person chose.
        edited = not known or chosen_edits(known, int(known[-1].number)) != edits
    made_by = record.page_turns_by if edited else None
    corrections = [correction.plain for correction in stored_corrections(record) if _counts(correction)]
    if corrections:
        steps.append(text_step(corrections))
        known = versions_of(db, int(record.id))
        if not edited and (not known or chosen_corrections(known, int(known[-1].number)) != corrections):
            edited, made_by = True, record.text_corrections_by
    return add(db, record, path, steps, edited=edited, made_by=made_by)


# --- where the pages came from ---------------------------------------------------------------------------------------


def source_facts(db: Session, record: FileRecord, path: str, pages: list[int]) -> dict[str, Any]:
    """Describe the file that is being cut or merged, *pages* starting at 1. The caller commits."""
    keep_present(db, record)
    digest = hash_file(path)
    numbers = [int(row.number) for row in versions_of(db, int(record.id)) if row.sha256 == digest]
    return {
        "file_id": int(record.id),
        "version": numbers[-1] if numbers else None,
        "sha256": digest,
        "pages": pages,
    }


def _stored_facts(db: Session, record: FileRecord) -> list[dict[str, Any]]:
    """What was noted when the file of this new document was written."""
    if record.split_parent_id:
        row = db.query(DocumentSplitProposal).filter_by(file_id=record.split_parent_id).first()
        parts = written_letters(load_data(row)) if row else []
        return [one["source"] for one in parts if one.get("name") == record.original_filename and one.get("source")]
    owner = DocumentMergeProposal.owner_id
    merged = (
        db.query(DocumentMergeProposal.merged_sources)
        .filter(
            DocumentMergeProposal.merged_filehash == record.filehash,
            DocumentMergeProposal.merged_sources.isnot(None),
            owner.is_(None) if record.owner_id is None else owner == record.owner_id,
        )
        .order_by(DocumentMergeProposal.id.desc())
        .first()
    )
    return json.loads(merged[0]) if merged else []


def add_sources(db: Session, record: FileRecord) -> None:
    """Write where the pages of a document came from that was cut or merged. The caller commits."""
    facts = _stored_facts(db, record)
    if record.split_parent_id and not facts:
        logger.warning("Document %s was cut from %s, but its pages were not noted", record.id, record.split_parent_id)
    for position, one in enumerate(facts):
        db.add(
            DocumentSource(
                file_id=record.id,
                position=position,
                source_file_id=one["file_id"],
                source_version=one["version"],
                sha256=one["sha256"],
                pages=json.dumps(one["pages"]),
                turns=json.dumps(one["turns"]) if one.get("turns") else None,
                created_at=datetime.now(timezone.utc),
            )
        )


# --- deletion --------------------------------------------------------------------------------------------------------


def stored_paths(db: Session, file_ids: Iterable[int]) -> dict[int, list[str]]:
    """The files that the versions of these documents name."""
    found: dict[int, list[str]] = {}
    rows = db.query(DocumentVersion.file_id, DocumentVersion.path).filter(
        DocumentVersion.file_id.in_(set(file_ids)), DocumentVersion.path.isnot(None)
    )
    for file_id, path in rows:
        found.setdefault(int(file_id), []).append(str(path))
    return found


def keep_only_received(db: Session, file_id: int, original: Path) -> None:
    """Of a stack kept as proof, only the received file and the one its letters were cut from stay (#2083)."""
    db.query(DocumentVersion).filter(
        DocumentVersion.file_id == file_id,
        DocumentVersion.number != 0,
        DocumentVersion.path.isnot(None),
        DocumentVersion.path.notin_({str(original), str(original.resolve())}),
    ).delete(synchronize_session=False)


def forget_sources(db: Session, file_ids: Iterable[int]) -> None:
    """These documents go for good: what was made from them keeps the checksum and the pages.

    SQLite does not enforce the foreign key and gives ids out again, so this is not left to the database.
    """
    db.execute(
        update(DocumentSource)
        .where(DocumentSource.source_file_id.in_(set(file_ids)))
        .values(source_file_id=None)
        .execution_options(synchronize_session=False)
    )


def forget_person(db: Session, user_id: str) -> None:
    """Take the name of a deleted account out of the versions it made of other people's documents."""
    for table, column in (
        (DocumentVersion, DocumentVersion.made_by),
        (FileRecord, FileRecord.page_turns_by),
        (FileRecord, FileRecord.text_corrections_by),
    ):
        db.execute(
            update(table)
            .where(column == user_id)
            .values({column.key: DELETED_PERSON})
            .execution_options(synchronize_session=False)
        )


# --- documents from before -------------------------------------------------------------------------------------------


def without_versions(db: Session, owner_id: str) -> Iterator[FileRecord]:
    """Yield the documents of *owner_id* that have no version yet, newest first."""
    before: int | None = None
    while True:
        query = db.query(FileRecord).filter(
            FileRecord.owner_id == owner_id,
            FileRecord.is_duplicate.is_(False),
            ~exists().where(DocumentVersion.file_id == FileRecord.id),
        )
        if before is not None:
            query = query.filter(FileRecord.id < before)
        rows = query.order_by(FileRecord.id.desc()).limit(_PAGE_SIZE).all()
        if not rows:
            return
        before = int(rows[-1].id)
        yield from rows


def record_older(db: Session, owner_id: str, *, limit: int, apply: bool) -> dict[str, Any]:
    """Give older documents number 0 and, as number 1, their present file. Reads and hashes, changes no file.

    Without *apply* nothing is written. A second run goes on where the first one ended.
    """
    result: dict[str, Any] = {"dry_run": not apply, "documents": 0, "without_original": 0, "not_linked": 0}
    for record in without_versions(db, owner_id):
        if result["documents"] >= limit:
            break
        if stored_file(record.original_file_path) is None and stored_file(record.processed_file_path) is None:
            result["without_original"] += 1
            continue
        result["documents"] += 1
        result["without_original"] += stored_file(record.original_file_path) is None
        if not apply:
            continue
        try:
            keep_present(db, record, copy=False)
        except OSError:
            # No hard links here. A copy of the whole archive is too much; the file gets its row before it is replaced.
            result["not_linked"] += 1
        db.commit()
    return result
