"""Find, store and apply merges of single-page scans (#1394).

The rules live in :mod:`app.utils.page_merge`; this module feeds them with a user's files and keeps the
proposals. A scan with ``dry_run`` only reports. A stored scan writes rows to ``document_merge_proposals`` and
nowhere else. Applying a proposal writes one new PDF and hands it to the normal intake; the source files, their
shares and their destinations stay as they are.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from pypdf import PdfWriter
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentMergeProposal, DocumentSplitProposal, FileRecord
from app.utils.active_tribe import tribe_for_part
from app.utils.document_versions import source_facts
from app.utils.filename_utils import sanitize_filename
from app.utils.page_completeness import completeness_detail
from app.utils.page_merge import MERGER_VERSION, MergeCandidate, MergeProposal, propose_merges
from app.utils.pdf_security import open_pdf_reader
from app.utils.protection import inherit_protection
from app.utils.received_pages import edited_copy, file_to_cut, page_total, with_edits
from app.utils.signed_pdf import add_page, signed_file

logger = logging.getLogger(__name__)

#: Open proposal states. ``applying`` counts as open until the merged file exists.
OPEN_STATUSES = ("proposed",)
#: Default and largest number of recent files one scan looks at.
DEFAULT_SCAN_LIMIT = 1000
MAX_SCAN_LIMIT = 5000


def _source_pdf(record: FileRecord) -> str | None:
    """Return a stored PDF of *record*, preferring the processed copy."""
    for path in (record.processed_file_path, record.local_filename, record.original_file_path):
        if path and os.path.exists(path):
            try:
                with open(path, "rb") as fh:
                    if fh.read(5) == b"%PDF-":
                        return path
            except OSError:
                continue
    return None


def page_count(record: FileRecord, split_counts: dict[int, int]) -> int | None:
    """Return the page count of *record* from what is stored, reading the PDF only as the last resort."""
    stored = completeness_detail(record).get("page_count")
    if isinstance(stored, int) and stored > 0:
        return stored
    if record.id in split_counts:
        return split_counts[record.id]
    path = _source_pdf(record)
    return page_total(path)


def _group(record: FileRecord) -> tuple[Any, ...]:
    return (record.owner_id, record.tenant_id, record.tribe_id, bool(record.is_private), record.source_integration_id)


def _candidate_query(db: Session, owner_id: str | None):
    query = db.query(FileRecord).filter(
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        FileRecord.split_parent_id.is_(None),
        FileRecord.ocr_text.isnot(None),
        or_(FileRecord.mime_type.is_(None), FileRecord.mime_type == "application/pdf"),
    )
    if owner_id is None:
        return query.filter(FileRecord.owner_id.is_(None))
    return query.filter(FileRecord.owner_id == owner_id)


def _files_in_open_or_applied(db: Session, owner_id: str | None) -> set[int]:
    """Files that are already in a proposal that is open or applied, so a scan does not propose them twice."""
    rows = (
        db.query(DocumentMergeProposal.file_ids)
        .filter(
            DocumentMergeProposal.owner_id.is_(None)
            if owner_id is None
            else DocumentMergeProposal.owner_id == owner_id,
            DocumentMergeProposal.status.in_(("proposed", "applying", "applied")),
        )
        .all()
    )
    taken: set[int] = set()
    for (raw,) in rows:
        try:
            taken.update(int(i) for i in json.loads(raw))
        except (TypeError, ValueError):
            continue
    return taken


def collect_candidates(db: Session, owner_id: str | None, *, limit: int = DEFAULT_SCAN_LIMIT) -> list[MergeCandidate]:
    """Return the owner's most recent single-page files with text, at most *limit* files looked at."""
    limit = max(1, min(limit, MAX_SCAN_LIMIT))
    records = _candidate_query(db, owner_id).order_by(FileRecord.created_at.desc()).limit(limit).all()
    ids = [r.id for r in records]
    split_counts = {
        file_id: count
        for file_id, count in db.query(DocumentSplitProposal.file_id, DocumentSplitProposal.page_count)
        .filter(DocumentSplitProposal.file_id.in_(ids), DocumentSplitProposal.page_count.isnot(None))
        .all()
    }
    taken = _files_in_open_or_applied(db, owner_id)
    candidates = []
    for record in records:
        if record.id in taken or record.created_at is None:
            continue
        if page_count(record, split_counts) != 1 or signed_file(record):
            continue
        candidates.append(
            MergeCandidate(file_id=record.id, created_at=record.created_at, group=_group(record), text=record.ocr_text)
        )
    return candidates


def merge_key(file_ids: list[int]) -> str:
    """Return the key that identifies one set of files, whatever their order."""
    return ",".join(str(i) for i in sorted(file_ids))


def scan(db: Session, owner_id: str | None, *, dry_run: bool = True, limit: int = DEFAULT_SCAN_LIMIT) -> dict:
    """Propose merges among the owner's recent single-page files.

    With *dry_run* nothing is written. Otherwise new proposals are stored; no ``FileRecord``, share or
    destination changes either way.
    """
    candidates = collect_candidates(db, owner_id, limit=limit)
    proposals: list[MergeProposal] = propose_merges(candidates)
    stored = 0
    if not dry_run:
        existing = {
            key
            for (key,) in db.query(DocumentMergeProposal.merge_key)
            .filter(DocumentMergeProposal.merge_key.in_([merge_key(p.file_ids) for p in proposals]))
            .all()
        }
        for proposal in proposals:
            key = merge_key(proposal.file_ids)
            if key in existing:
                continue
            db.add(
                DocumentMergeProposal(
                    owner_id=owner_id,
                    first_file_id=proposal.file_ids[0],
                    merge_key=key,
                    file_ids=json.dumps(proposal.file_ids),
                    status="proposed",
                    confidence=proposal.confidence,
                    reasons=json.dumps(proposal.reasons),
                    merger_version=MERGER_VERSION,
                )
            )
            stored += 1
        db.commit()
    logger.info(
        "Merge scan: %d candidates, %d proposals, %d stored (dry_run=%s)",
        len(candidates),
        len(proposals),
        stored,
        dry_run,
    )
    return {
        "dry_run": dry_run,
        "candidates": len(candidates),
        "proposals": [p.to_dict() for p in proposals],
        "stored": stored,
        "merger_version": MERGER_VERSION,
    }


def proposal_file_ids(row: DocumentMergeProposal) -> list[int]:
    """Return the source file ids of *row* in page order."""
    try:
        return [int(i) for i in json.loads(row.file_ids)]
    except (TypeError, ValueError):
        return []


def merge_dir() -> str:
    """Folder for merged PDFs before the intake takes them."""
    return os.path.join(settings.workdir, "tmp", "merged")


def write_merged_pdf(db: Session, records: list[FileRecord], out_path: str) -> tuple[str, list[dict[str, Any]]]:
    """Write the pages of *records*, in this order, to *out_path*. They come from the received files where possible.

    Returns the SHA-256 of the result and what each source was at this moment.
    """
    writer = PdfWriter()
    sources = []
    for record in records:
        shown = _source_pdf(record)
        found = file_to_cut(record, shown, page_total(shown))
        if found is None:
            raise FileNotFoundError(f"no stored PDF for file {record.id}")
        if signed_file(record):
            raise ValueError(f"file {record.id} is signed")
        path, edits = found
        upright = edited_copy(path, edits, f"{out_path}.{record.id}.part", [range(len(edits.pages))]) if edits else None
        try:
            with open(upright or path, "rb") as fh:
                reader = open_pdf_reader(fh)
                for page in reader.pages:
                    add_page(writer, page)
                facts = source_facts(db, record, path, list(range(1, len(reader.pages) + 1)))
                sources.append(with_edits(facts, edits))
                db.commit()  # Reading and writing the other files takes long, and nobody should wait for it.
        finally:
            if upright:
                os.unlink(upright)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as out:
        writer.write(out)
    digest = hashlib.sha256()
    with open(out_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest(), sources


def merged_filename(records: list[FileRecord], proposal_id: int) -> str:
    """Return a clean name for the merged PDF, based on the first page's file name."""
    first = records[0].original_filename or f"document-{records[0].id}.pdf"
    stem = os.path.splitext(os.path.basename(first))[0]
    safe = sanitize_filename(stem) or "document"
    return f"{safe}_merged{proposal_id}.pdf"


def _sources(db: Session, row: DocumentMergeProposal) -> list[FileRecord]:
    return db.query(FileRecord).filter(FileRecord.id.in_(proposal_file_ids(row))).all()


def protect_new_file(db: Session, record: FileRecord) -> None:
    """Give a file that is just being created the privacy and protection level of what it was made from (#1577).

    Called by the intake before the first commit, so a merged file or a part of a stack is never open, not even
    for a moment. The caller commits.
    """
    if record.split_parent_id:
        parent = db.get(FileRecord, record.split_parent_id)
        if parent is not None:
            inherit_protection(record, [parent], manual_only=True)
        return
    owner = DocumentMergeProposal.owner_id
    rows = db.query(DocumentMergeProposal).filter(
        DocumentMergeProposal.merged_filehash == record.filehash,
        owner.is_(None) if record.owner_id is None else owner == record.owner_id,
    )
    for row in rows.all():
        sources = _sources(db, row)
        inherit_protection(record, sources)
        # Parts from different Tribes make a personal document; otherwise it goes where its parts are (#1844).
        targets = {tribe_for_part(source, record.owner_id) for source in sources}
        if len(targets) == 1:
            record.filing_tribe_id = targets.pop()


def link_merged_file(db: Session, row: DocumentMergeProposal) -> FileRecord | None:
    """Find the file the intake created for an applied proposal and remember it.

    The intake runs in a worker, so the new file is matched by its hash once it exists. The merged file keeps
    the privacy flag and the protection level of its sources.
    """
    if row.merged_file_id or not row.merged_filehash:
        return db.get(FileRecord, row.merged_file_id) if row.merged_file_id else None
    query = db.query(FileRecord).filter(FileRecord.filehash == row.merged_filehash)
    query = query.filter(FileRecord.owner_id.is_(None) if row.owner_id is None else FileRecord.owner_id == row.owner_id)
    record = query.order_by(FileRecord.id).first()
    if record is None:
        return None
    inherit_protection(record, _sources(db, row))
    row.merged_file_id = record.id
    db.commit()
    return record


def is_stale_applying(row: DocumentMergeProposal, now: datetime | None = None) -> bool:
    """True when an ``applying`` proposal has been stuck long enough to try again."""
    if row.status != "applying" or row.resolved_at is None:
        return False
    now = now or datetime.now(timezone.utc)
    resolved_at = row.resolved_at if row.resolved_at.tzinfo else row.resolved_at.replace(tzinfo=timezone.utc)
    return now - resolved_at > timedelta(minutes=30)
