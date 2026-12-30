"""Split a new stack scan into one file per document before it is processed (#1355).

``process_document`` hands a new multi-page PDF to :func:`split_incoming_document`
when ``SPLIT_ON_INGEST_ENABLED`` is on. The task runs the same check as the dry
run (rules, page OCR, AI). When it finds several documents with enough
confidence (``SPLIT_ON_INGEST_MIN_CONFIDENCE``), it writes one PDF per document and queues each as a new upload
linked to the scan by ``split_parent_id``. The scan itself keeps its immutable
original but gets no metadata and no delivery. In every other case (one
document, unclear, error) the scan continues through the normal pipeline in one
piece, so nothing is lost.

Durability: the proposal row works as an outbox. It is set to ``checking``
before the check and to ``applying`` (with the written part files and which of
them are queued) before any part is handed on. Only after every part is queued
does it become ``applied``. The task acks late, retries when the broker refuses
a message, and :func:`resume_stalled_splits` (beat, every 15 minutes) restarts
any scan left in ``checking`` or ``applying``. Resuming never writes or queues
a part twice. The same sweep removes the part files once every part has its own
immutable original.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from math import ceil

from celery.exceptions import SoftTimeLimitExceeded

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import DocumentSplitProposal, FileProcessingStep, FileRecord
from app.tasks.document_split import (
    STATUS_NEEDS_REVIEW,
    STATUS_PROPOSED,
    analyse_pdf,
    source_pdf_path,
    store_proposal,
)
from app.utils.attention_items import produce_split, safe_produce
from app.utils.document_facts import retire_scan_facts
from app.utils.document_recipients import add_sheet_recipient
from app.utils.document_versions import source_facts
from app.utils.filename_utils import sanitize_filename
from app.utils.logging import log_task_progress
from app.utils.page_turns import PageEdits
from app.utils.pass_on import address_to, deliver_to
from app.utils.pdf_security import classify_pdf_input
from app.utils.received_pages import edited_copy, file_to_cut, with_edits
from app.utils.separator_codes import sheet_before
from app.utils.signed_pdf import add_page
from app.utils.split_edit import back_to_earlier, dropped_pages, ranges_of, written_letters
from app.utils.split_start import seconds_left
from app.utils.upcoming import invalidate_upcoming_counts

logger = logging.getLogger(__name__)

STATUS_APPLIED = "applied"
STATUS_CHECKING = "checking"
STATUS_APPLYING = "applying"
STALLED_AFTER = timedelta(minutes=20)


def write_parts(
    pdf_path: str, parts: list[tuple[int, int]], out_dir: str, stem: str, dropped: set[int] | None = None
) -> list[tuple[str, str]]:
    """Write one PDF per ``(first, last)`` page range (0-based, inclusive), without the *dropped* pages.

    Returns ``(path, filename)`` pairs in document order.
    """
    from pypdf import PdfWriter

    from app.utils.pdf_security import open_pdf_reader

    os.makedirs(out_dir, exist_ok=True)
    safe_stem = sanitize_filename(stem) or "scan"
    written: list[tuple[str, str]] = []
    with open(pdf_path, "rb") as fh:
        reader = open_pdf_reader(fh)
        total = len(parts)
        for index, (first, last) in enumerate(parts, start=1):
            writer = PdfWriter()
            for page in range(first, last + 1):
                if not dropped or page not in dropped:
                    add_page(writer, reader.pages[page])
            name = f"{safe_stem}_part{index:02d}of{total:02d}.pdf"
            path = os.path.join(out_dir, name)
            with open(path, "wb") as out:
                writer.write(out)
            written.append((path, name))
    return written


def _page_numbers(first: int, last: int, dropped: set[int] | None = None) -> list[int]:
    return [page + 1 for page in range(first, last + 1) if not dropped or page not in dropped]


def _parts_from_values(values: dict) -> list[tuple[int, int]]:
    data = json.loads(values.get("parts") or "{}")
    return [(int(p["start_page"]), int(p["end_page"])) for p in data.get("parts", [])]


def _sheets_before_parts(values: dict) -> list[str | None]:
    """Return, per proposed part, the id of the separator sheet directly in front of it (#1487)."""
    try:
        data = json.loads(values.get("parts") or "{}")
    except ValueError:
        return []
    # Fresh analyses pass the map in memory. Stored proposals can have JSON page keys.
    raw_codes = values.get("separator_codes") or data.get("separator_codes") or {}
    codes = {int(page): str(sheet) for page, sheet in raw_codes.items()}
    if not codes:
        return []
    skipped = data.get("skipped_pages") or []
    return [sheet_before(int(part["start_page"]), codes, skipped) for part in data.get("parts", [])]


def _close_parent_steps(db, file_id: int, message: str) -> None:
    now = datetime.now(timezone.utc)
    steps = (
        db.query(FileProcessingStep)
        .filter(
            FileProcessingStep.file_id == file_id,
            FileProcessingStep.status.in_(("pending", "in_progress")),
        )
        .all()
    )
    for step in steps:
        step.status = "skipped"
        step.error_message = message
        step.completed_at = now


def _continue_in_one_piece(record_id: int, path: str, name: str | None, owner_id, source_integration_id) -> None:
    from app.tasks.process_document import process_document

    process_document.delay(
        path,
        name,
        file_id=record_id,
        owner_id=owner_id,
        source_integration_id=source_integration_id,
        split_checked=True,
    )


def never_read(db, record: FileRecord) -> bool:
    """Whether a scan was split right away on intake, so that it has no text, title or copy of its own yet."""
    if record.ai_metadata or record.processed_file_path:
        return False
    running = db.query(FileProcessingStep.id).filter(
        FileProcessingStep.file_id == record.id, FileProcessingStep.status.in_(("pending", "in_progress"))
    )
    return running.first() is None


def read_whole_scan(record: FileRecord) -> bool:
    """Queue a split scan for the normal processing and delivery in one piece; ``False`` without a file."""
    original = record.original_file_path
    path = original if original and os.path.exists(original) else source_pdf_path(record)
    if path is None:
        return False
    _continue_in_one_piece(
        int(record.id), path, record.original_filename, record.owner_id, record.source_integration_id
    )
    return True


def _split_dir(file_id: int, earlier: int = 0) -> str:
    """The folder for the new letters. Those of an *earlier* division may still wait in theirs to be read."""
    return os.path.join(settings.workdir, "tmp", f"split-{file_id}" + (f"-{earlier + 1}" if earlier else ""))


def _same_letter(db, file_id: int, source: dict, data: dict) -> tuple[str, FileRecord] | None:
    """A letter of an earlier division with exactly the pages in *source*, unless the person deleted it."""
    for part in written_letters({"earlier": data.get("earlier")}):
        if part.get("source") == source:
            letter = (
                db.query(FileRecord)
                .filter(FileRecord.split_parent_id == file_id, FileRecord.original_filename == part["name"])
                .first()
            )
            if letter is not None:
                return part["name"], letter
    return None


def _load_outbox(db, file_id: int, *, lock: bool = False) -> tuple[DocumentSplitProposal | None, dict]:
    query = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id)
    row = (query.populate_existing().with_for_update() if lock else query).first()
    data: dict = {}
    if row is not None and row.parts:
        try:
            data = json.loads(row.parts)
        except ValueError:
            data = {}
    return row, data


def _child_exists(db, file_id: int, name: str) -> bool:
    return (
        db.query(FileRecord.id)
        .filter(FileRecord.split_parent_id == file_id, FileRecord.original_filename == name)
        .first()
        is not None
    )


def _manual_source(record: FileRecord, page_count: int | None) -> tuple[str, PageEdits | None] | None:
    """Return the PDF to cut for a split a person asked for, and how its pages have to stand first."""
    return file_to_cut(record, source_pdf_path(record), page_count)


def _write_manual_parts(file_id: int) -> bool:
    """Write the part files of a split a person asked for and record them in the outbox.

    When the parts cannot be written, the proposal goes back to the review list and ``False`` is returned.
    """
    with SessionLocal() as db:
        row, data = _load_outbox(db, file_id)
        record = db.get(FileRecord, file_id)
        if row is None or record is None:
            return False
        ranges = ranges_of(data)
        found = _manual_source(record, row.page_count)
        stem = os.path.splitext(record.original_filename or "scan")[0]
        earlier = len(data.get("earlier") or [])
        if earlier:
            stem = f"{stem}_{earlier + 1}"  # the letters of a scan are told apart by their names
        out_dir = _split_dir(file_id, earlier)
        shutil.rmtree(out_dir, ignore_errors=True)  # leftovers of an attempt that was never recorded
        try:
            if found is None:
                raise FileNotFoundError("no PDF with the reviewed pages")
            path, edits = found
            dropped = dropped_pages(data)
            if edits:
                groups = [{*range(first, last + 1)} - dropped for first, last in ranges]
                upright = edited_copy(path, edits, os.path.join(out_dir, "upright.pdf"), groups)
                written = write_parts(upright, ranges, out_dir, stem, dropped)
                os.unlink(upright)
            else:
                written = write_parts(path, ranges, out_dir, stem, dropped)
            source = source_facts(db, record, path, [])
        except Exception as exc:  # noqa: BLE001 - nothing was handed on yet, let the person decide again
            logger.warning("Split by hand failed for file_id=%s: %s", file_id, type(exc).__name__)
            shutil.rmtree(out_dir, ignore_errors=True)
            if back_to_earlier(row):
                db.commit()
                return False
            asked = data.pop("ingest", None) or {}
            data["apply_failed"] = True
            row.status = STATUS_PROPOSED
            row.review = row.reviewed_by = row.reviewed_at = None
            row.parts = json.dumps(data)
            if asked.get("token"):
                safe_produce("split", produce_split, db, file_id)  # it was a question, so it is asked again
            db.commit()
            return False
        data["ingest"]["dir"] = out_dir
        people = data["ingest"].get("people") or [[] for _ in written]
        data["ingest"]["parts"] = entries = []
        deliveries = []
        for (p, n), who, pages in zip(written, people, ranges, strict=True):
            facts = with_edits(source | {"pages": _page_numbers(*pages, dropped)}, edits)
            same = _same_letter(db, file_id, facts, data)
            if same is not None:
                # Its borders did not change, so it stays the document it is.
                os.unlink(p)
                letter = same[1]
                deliveries.append((letter, address_to(db, letter, who) if who else []))
            entries.append(
                {
                    "path": p,
                    "name": same[0] if same is not None else n,
                    "queued": same is not None,
                    "sheet_id": None,
                    "people": who,
                    "source": facts,
                }
            )
        row.parts = json.dumps(data)
        db.commit()
        for letter, added in deliveries:
            deliver_to(letter, added)
    return True


def _hand_on_parts(task_id: str, file_id: int) -> dict:
    """Queue every part of an ``applying`` scan that is not queued yet, then mark it ``applied``."""
    from app.tasks.process_document import process_document

    with SessionLocal() as db:
        _, data = _load_outbox(db, file_id)
        ingest = data.get("ingest") or {}
    if ingest.get("manual") and not ingest.get("parts") and not _write_manual_parts(file_id):
        return {"status": "failed", "file_id": file_id}

    with SessionLocal() as db:
        row, data = _load_outbox(db, file_id)
        ingest = data.get("ingest") or {}
        parts = ingest.get("parts") or []
    if row is None or not parts:
        return {"status": "missing", "file_id": file_id}

    for index, part in enumerate(parts):
        if part.get("queued"):
            continue
        with SessionLocal() as db:
            already = _child_exists(db, file_id, part["name"])
        if not already:
            if not os.path.exists(part["path"]):
                raise FileNotFoundError(f"split part {index + 1} of file_id={file_id} is missing")
            # Only sent when there is somebody, so that a worker of the version before still accepts every other part.
            addressed = {"addressee_ids": part["people"]} if part.get("people") else {}
            process_document.delay(
                part["path"],
                part["name"],
                owner_id=ingest.get("owner_id"),
                source_integration_id=ingest.get("source_integration_id"),
                split_parent_id=file_id,
                recipient_sheet_id=part.get("sheet_id"),
                **addressed,
            )
        with SessionLocal() as db:
            row, data = _load_outbox(db, file_id)
            data["ingest"]["parts"][index]["queued"] = True
            row.parts = json.dumps(data)
            db.commit()

    message = f"Split into {len(parts)} documents"
    with SessionLocal() as db:
        row, _ = _load_outbox(db, file_id)
        db.refresh(row, with_for_update=True)  # the person may be choosing right now to keep the whole scan
        row.status = STATUS_APPLIED
        _close_parent_steps(db, file_id, message)
        db.flush()  # never_read must see the closed steps
        record = db.get(FileRecord, file_id)
        retire_scan_facts(db, file_id)
        owner_id = record.owner_id if record is not None else None
        if row.keep_whole and record is not None and never_read(db, record):
            read_whole_scan(record)  # before the commit: when the broker refuses, the retry comes back here
        db.commit()
    if owner_id:
        invalidate_upcoming_counts(owner_id)
    log_task_progress(task_id, "split_document", "success", message, file_id=file_id)
    return {"status": STATUS_APPLIED, "file_id": file_id, "parts": len(parts)}


@celery.task(
    name="split_incoming_document",
    bind=True,
    soft_time_limit=900,
    time_limit=960,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=5,
)
def split_incoming_document(
    self,
    file_id: int,
    owner_id: str | None = None,
    source_integration_id: int | None = None,
    token: str | None = None,
) -> dict:
    """Split the new scan *file_id* into documents, or let it continue in one piece.

    *token* names a split that a person asked for by answering the question about the scan. When the answer was
    taken back meanwhile, nothing happens.

    Safe to run again for the same scan: a finished scan is left alone and a
    half-finished hand-off is resumed.
    """
    task_id = self.request.id
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        row, data = _load_outbox(db, file_id)
        # A split a person asked for looks for a usable copy itself.
        asked = data.get("ingest") or {}
        manual = row is not None and row.status == STATUS_APPLYING and bool(asked.get("manual"))
        if token is not None:
            if not manual or asked.get("token") != token:
                return {"status": "outdated", "file_id": file_id}
            if (left := seconds_left(asked.get("hold_until"))) > 0:
                # This worker's clock is behind: the person may still take the answer back.
                split_incoming_document.apply_async(args=(file_id,), kwargs={"token": token}, countdown=ceil(left))
                return {"status": "waiting", "file_id": file_id}
        if record is None or (
            not manual and (not record.original_file_path or not os.path.exists(record.original_file_path))
        ):
            logger.warning("Split on ingest: file_id=%s has no original to split", file_id)
            return {"status": "missing", "file_id": file_id}
        path = record.original_file_path
        working_path = record.local_filename
        name = record.original_filename
        if row is not None and row.status == STATUS_APPLIED:
            return {"status": STATUS_APPLIED, "file_id": file_id, "resumed": False}
        if row is not None and row.status in (STATUS_CHECKING, STATUS_APPLYING) and owner_id is None:
            # A resumed run (sweep or retry) takes the owner from the outbox.
            ingest = data.get("ingest") or {}
            owner_id = ingest.get("owner_id")
            source_integration_id = ingest.get("source_integration_id")
        resume = row is not None and row.status == STATUS_APPLYING
        if not resume:
            # Outbox marker: this scan is inside the split check and must come out of it.
            store_proposal(
                db,
                file_id,
                {
                    "status": STATUS_CHECKING,
                    "parts": json.dumps(
                        {"ingest": {"owner_id": owner_id, "source_integration_id": source_integration_id}}
                    ),
                },
            )
            db.commit()

    try:
        if resume:
            return _hand_on_parts(task_id, file_id)
        # The immutable original of a base64 upload is still text. Split the
        # decoded PDF that process_document counted, including on a resumed check.
        if working_path and working_path != path and os.path.isfile(working_path):
            with open(path, "rb") as source:
                if classify_pdf_input(source) == "base64_encoded_pdf":
                    path = working_path
        return _check_and_hand_on(task_id, file_id, path, name, owner_id, source_integration_id)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        # Most likely the broker refused a message. Everything done so far is stored, so a retry resumes.
        logger.warning("Split on ingest hand-off failed for file_id=%s: %s", file_id, type(exc).__name__)
        raise self.retry(exc=exc, countdown=60)


def _check_and_hand_on(
    task_id: str, file_id: int, path: str, name: str | None, owner_id, source_integration_id
) -> dict:
    log_task_progress(task_id, "split_document", "in_progress", "Checking for several documents", file_id=file_id)
    try:
        values = analyse_pdf(path, file_id=file_id, ai_votes=int(getattr(settings, "split_on_ingest_ai_votes", 2)))
    except SoftTimeLimitExceeded:
        values = {"status": "error", "detail": "time_limit"}
    except Exception as exc:  # noqa: BLE001 - never lose the scan because the check failed
        logger.warning("Split on ingest failed for file_id=%s: %s", file_id, type(exc).__name__)
        values = {"status": "error", "detail": type(exc).__name__}

    parts = _parts_from_values(values) if values.get("status") == STATUS_PROPOSED else []
    min_confidence = float(getattr(settings, "split_on_ingest_min_confidence", 0.6))
    if len(parts) >= 2 and float(values.get("confidence") or 0.0) < min_confidence:
        # Too unsure to cut the scan on its own: keep it whole and leave the proposal for review.
        values = {**values, "status": STATUS_NEEDS_REVIEW, "detail": f"below_ingest_threshold:{values.get('detail')}"}
        parts = []

    written: list[tuple[str, str]] = []
    if len(parts) >= 2:
        out_dir = _split_dir(file_id)
        shutil.rmtree(out_dir, ignore_errors=True)  # leftovers of an attempt that never reached "applying"
        stem = os.path.splitext(name or os.path.basename(path))[0]
        try:
            written = write_parts(path, parts, out_dir, stem)
            with SessionLocal() as db:
                source = source_facts(db, db.get(FileRecord, file_id), path, [])
                db.commit()
        except Exception as exc:  # noqa: BLE001 - fall back to one piece
            logger.warning("Writing split parts failed for file_id=%s: %s", file_id, type(exc).__name__)
            shutil.rmtree(out_dir, ignore_errors=True)
            values = {**values, "status": STATUS_NEEDS_REVIEW, "detail": f"write_failed:{type(exc).__name__}"}
            written = []

    sheet_ids = _sheets_before_parts(values)
    if len(written) < 2:
        if len(sheet_ids) == 1 and sheet_ids[0]:
            # One document behind a sheet printed for a person: the whole scan goes to that person too.
            with SessionLocal() as db:
                add_sheet_recipient(db, file_id, sheet_ids[0], owner_id)
                db.commit()
                # A sheet can hand a Tribe inbox document to a person: follow the new owner.
                record = db.get(FileRecord, file_id)
                if record is not None and record.owner_id:
                    owner_id = record.owner_id
        # Hand on first, then record the result: if the record is lost, the sweep hands the scan on again,
        # which at worst processes it twice instead of never.
        _continue_in_one_piece(file_id, path, name, owner_id, source_integration_id)
        with SessionLocal() as db:
            store_proposal(db, file_id, values)
            db.commit()
        log_task_progress(
            task_id,
            "split_document",
            "success",
            "One document, processing in one piece",
            file_id=file_id,
            detail=f"status={values.get('status')} detail={values.get('detail')}",
        )
        return {"status": "single", "file_id": file_id, "check": values.get("status")}

    decided = json.loads(values.get("parts") or "{}")
    decided["ingest"] = {
        "owner_id": owner_id,
        "source_integration_id": source_integration_id,
        "dir": _split_dir(file_id),
        "parts": [
            {
                "path": p,
                "name": n,
                "queued": False,
                "sheet_id": sheet_ids[i] if i < len(sheet_ids) else None,
                "source": source | {"pages": _page_numbers(*parts[i])},
            }
            for i, (p, n) in enumerate(written)
        ],
    }
    with SessionLocal() as db:
        store_proposal(db, file_id, {**values, "status": STATUS_APPLYING, "parts": json.dumps(decided)})
        db.commit()
    return _hand_on_parts(task_id, file_id)


def _parts_have_originals(db, file_id: int, parts: list[dict]) -> bool:
    for part in parts:
        child = (
            db.query(FileRecord)
            .filter(FileRecord.split_parent_id == file_id, FileRecord.original_filename == part["name"])
            .first()
        )
        if child is None or not child.original_file_path or not os.path.exists(child.original_file_path):
            return False
    return True


def _part_folders(data: dict) -> list[dict]:
    """The records of all divisions of a scan, each with the folder that its letters were written to."""
    return [one["ingest"] for one in (data, *(data.get("earlier") or [])) if one.get("ingest")]


def _done_with(db, file_id: int, ingest: dict) -> bool:
    """Whether the part files of one division are still there although every letter has its own original."""
    out_dir = ingest.get("dir")
    if not out_dir or ingest.get("cleaned") or not os.path.isdir(out_dir):
        return False
    return _parts_have_originals(db, file_id, ingest.get("parts") or [])


@celery.task(name="resume_stalled_splits", soft_time_limit=240, time_limit=300)
def resume_stalled_splits() -> dict:
    """Restart scans stuck in the split check and remove part files that are no longer needed."""
    cutoff = datetime.now(timezone.utc) - STALLED_AFTER
    resumed: list[int] = []
    cleaned = 0
    with SessionLocal() as db:
        stalled = (
            db.query(DocumentSplitProposal.file_id, DocumentSplitProposal.updated_at)
            .filter(DocumentSplitProposal.status.in_((STATUS_CHECKING, STATUS_APPLYING)))
            .all()
        )
        for file_id, changed in stalled:
            when = changed.replace(tzinfo=timezone.utc) if changed is not None and changed.tzinfo is None else changed
            if when is None or when < cutoff:
                resumed.append(file_id)

        waiting: list[int] = []
        applied = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.status == STATUS_APPLIED).all()
        for row in applied:
            try:
                data = json.loads(row.parts or "{}")
            except ValueError:
                continue
            if any(_done_with(db, row.file_id, one) for one in _part_folders(data)):
                waiting.append(row.file_id)
        for file_id in waiting:
            # Read again under the lock: somebody may just be dividing the scan anew.
            row, data = _load_outbox(db, file_id, lock=True)
            if row is not None and row.status == STATUS_APPLIED:
                for ingest in _part_folders(data):
                    if _done_with(db, file_id, ingest):
                        shutil.rmtree(ingest["dir"], ignore_errors=True)
                        ingest["cleaned"] = True
                        cleaned += 1
                row.parts = json.dumps(data)
            db.commit()

    for file_id in resumed:
        logger.info("Resuming stalled split for file_id=%s", file_id)
        split_incoming_document.delay(file_id)
    return {"resumed": len(resumed), "cleaned": cleaned}
