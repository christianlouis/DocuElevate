"""Dry run for splitting multi-letter scans (#1355).

``scan_split_candidates`` walks the stored PDFs in id order, proposes a split
for each with :mod:`app.utils.document_boundaries`, and stores the proposal in
``document_split_proposals``. It never changes a ``FileRecord``, a share or a
destination. It works in batches and queues the next batch itself, so a run
over a large corpus can be stopped and resumed from the last file id.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from celery.result import AsyncResult
from sqlalchemy import or_

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import DocumentSplitProposal, FileRecord
from app.utils.ai_consent import ai_allowed_for, ai_blocked_scope, ai_enabled_for_file
from app.utils.document_boundaries import (
    DETECTOR_VERSION,
    SplitProposal,
    extract_page_texts,
    propose_separator_split,
    propose_split,
)
from app.utils.intake_people import people_decide_ai
from app.utils.separator_codes import find_separator_codes
from app.utils.signed_pdf import signed_file
from app.utils.split_ai import AI_REVIEW_BELOW, AISplitResult, ai_split, feedback_text, ocr_page_texts
from app.utils.split_edit import (
    LOCKED_STATUSES,
    droppable_pages,
    load_data,
    protected_filter,
    ranges_of,
)

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 500

STATUS_SINGLE = "single"
STATUS_PROPOSED = "proposed"
STATUS_NEEDS_REVIEW = "needs_review"
STATUS_SKIPPED = "skipped"
STATUS_ERROR = "error"


def _is_pdf(record: FileRecord) -> bool:
    mime = (record.mime_type or "").lower()
    if mime:
        return mime == "application/pdf"
    name = record.original_filename or record.local_filename or ""
    return name.lower().endswith(".pdf")


def source_pdf_path(record: FileRecord) -> str | None:
    """Return the first existing PDF for *record* that is likely to carry a text layer."""
    for path in (record.processed_file_path, record.local_filename, record.original_file_path):
        if path and os.path.exists(path) and (path.lower().endswith(".pdf") or _starts_like_pdf(path)):
            return path
    return None


def _starts_like_pdf(path: str) -> bool:
    """True when *path* is a PDF without a .pdf name (e.g. an IMAP staging file)."""
    try:
        with open(path, "rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def analyse_file(
    record: FileRecord,
    *,
    use_ai: bool | None = None,
    owner_allows_ai: bool | None = None,
    feedback: str | None = None,
) -> dict:
    """Propose a split for one file and return the row values to store.

    Does not touch the database; the caller stores the result. The AI step only
    runs when the file's owner and its source allow AI processing;
    *owner_allows_ai* lets a batch pass a cached answer.
    """
    path = source_pdf_path(record)
    if not path:
        return {"status": STATUS_SKIPPED, "detail": "pdf_not_found"}
    if signed_file(record):
        return {"status": STATUS_SKIPPED, "detail": "signed"}
    if getattr(record, "ai_source_locked", False):
        owner_allows_ai = False
    elif getattr(record, "tribe_intake", False):
        owner_allows_ai = None  # the people named on the pages decide, see analyse_pdf
    elif owner_allows_ai is None:
        owner_allows_ai = ai_allowed_for(
            record.owner_id, getattr(record, "source_integration_id", None), getattr(record, "tribe_id", None)
        )
    return analyse_pdf(path, use_ai=use_ai, file_id=record.id, owner_allows_ai=owner_allows_ai, feedback=feedback)


def analyse_pdf(
    path: str,
    *,
    use_ai: bool | None = None,
    file_id: int | None = None,
    owner_allows_ai: bool | None = None,
    ai_votes: int = 1,
    feedback: str | None = None,
    read_pages: Callable[[str], list[str]] | None = None,
    splitter: Callable[..., AISplitResult] | None = None,
) -> dict:
    """Propose a split for the PDF at *path* and return the row values to store.

    Scans without a text layer are read page by page with OCR first (when
    ``SPLIT_PAGE_OCR_ENABLED``). When the scan contains separator sheets, it is
    split exactly at them, without heuristics or AI. Otherwise, when the rules find more than one document or
    are unsure about a page, the AI model decides the boundaries (when
    ``SPLIT_AI_REVIEW_ENABLED`` or *use_ai*). With *ai_votes* > 1 the model is
    asked that many times; when the answers disagree, the file goes to review.
    *feedback* is what a person said about an earlier division; with it the AI
    model is asked even when the rules see a single document.
    *read_pages* and *splitter* replace the page OCR and the AI question; the quality
    measurement (:mod:`app.utils.quality_set`) uses them to reuse texts and count costs.
    """
    try:
        texts = extract_page_texts(path)
    except ValueError as exc:
        return {"status": STATUS_SKIPPED, "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a broken PDF must not stop the run
        logger.warning("Split check could not read file_id=%s: %s", file_id, type(exc).__name__)
        return {"status": STATUS_ERROR, "detail": type(exc).__name__}

    if len(texts) < 2:
        return {"status": STATUS_SINGLE, "page_count": len(texts), "part_count": 1, "confidence": 1.0}
    codes: dict[int, str] = {}
    if getattr(settings, "split_separator_codes_enabled", True):
        codes = find_separator_codes(path, len(texts))
    code_pages = set(codes)
    ocr_used = False
    no_text = False
    if not any(t.strip() for t in texts):
        if getattr(settings, "split_page_ocr_enabled", True):
            texts = (read_pages or ocr_page_texts)(path)
            ocr_used = True
        no_text = not any(t.strip() for t in texts)
        if no_text and not code_pages:
            detail = "no_text_after_ocr" if ocr_used else "no_text_layer"
            return {"status": STATUS_SKIPPED, "page_count": len(texts), "detail": detail}

    separated = propose_separator_split(texts, code_pages, keep_empty_pages=no_text)
    if separated is not None:
        # Separator sheets are the scanning person's own instruction: no heuristics, no AI, no second guessing.
        values = _rule_values(separated)
        if codes:
            # Ingest needs the sheet IDs as well as the page boundaries. Keep
            # them out of the stored proposal used by previews and dry runs.
            values["separator_codes"] = codes
        values["detail"] = ("separator_codes" if code_pages else "separator_sheets") + ("_page_ocr" if ocr_used else "")
        return values

    proposal = propose_split(texts)
    values = _rule_values(proposal)
    if ocr_used:
        values["detail"] = "page_ocr"

    ai_wanted = getattr(settings, "split_ai_review_enabled", False) if use_ai is None else use_ai
    if ai_wanted and (proposal.is_split or proposal.needs_review or feedback):
        ask = splitter or ai_split
        if owner_allows_ai is None:
            owner_allows_ai = people_decide_ai(file_id, texts)
            if owner_allows_ai is None:
                owner_allows_ai = ai_enabled_for_file(file_id)
            elif owner_allows_ai:
                # The task started before anybody knew whom the pages are for, so its guard may still block AI.
                ask = _allowed(ask)
        if not owner_allows_ai:
            values["detail"] = "ai_disabled_for_account"
            return values
        rule_parts = [(p.start_page, p.end_page) for p in proposal.parts]
        extra = {"feedback": feedback} if feedback else {}
        try:
            result = ask(texts, rule_parts, **extra)
        except Exception as exc:  # noqa: BLE001 - keep the rule proposal, a person decides
            logger.warning("AI split review failed for file_id=%s: %s", file_id, type(exc).__name__)
            values["status"] = STATUS_NEEDS_REVIEW
            values["detail"] = f"ai_failed:{type(exc).__name__}"
            return values
        agree = True
        votes = [result.parts]
        for _ in range(max(ai_votes, 1) - 1):
            try:
                again = ask(texts, rule_parts, **extra)
            except Exception as exc:  # noqa: BLE001 - an unusable second answer counts as disagreement
                logger.warning("AI split vote failed for file_id=%s: %s", file_id, type(exc).__name__)
                agree = False
                break
            votes.append(again.parts)
            agree = agree and again.parts == result.parts
        decided = result.to_dict()
        decided["rules"] = proposal.to_dict()
        if len(votes) > 1:
            decided["votes"] = [[{"start_page": a, "end_page": b} for a, b in parts] for parts in votes]
        if result.confidence < AI_REVIEW_BELOW or not agree:
            status = STATUS_NEEDS_REVIEW
        elif len(result.parts) > 1:
            status = STATUS_PROPOSED
        else:
            status = STATUS_SINGLE
        values = {
            "status": status,
            "page_count": proposal.page_count,
            "part_count": len(result.parts),
            "confidence": round(result.confidence, 3),
            "parts": json.dumps(decided),
            "detail": ("ai_page_ocr" if ocr_used else "ai") + ("" if agree else "_disagree"),
        }
    return values


def _allowed(ask: Callable[..., AISplitResult]) -> Callable[..., AISplitResult]:
    """Return *ask* so that it runs although the guard of the running task blocks AI."""

    def run(*args: Any, **kwargs: Any) -> AISplitResult:
        with ai_blocked_scope(False):
            return ask(*args, **kwargs)

    return run


def _rule_values(proposal: SplitProposal) -> dict:
    if proposal.needs_review:
        status = STATUS_NEEDS_REVIEW
    elif proposal.is_split:
        status = STATUS_PROPOSED
    else:
        status = STATUS_SINGLE
    return {
        "status": status,
        "page_count": proposal.page_count,
        "part_count": proposal.part_count,
        "confidence": round(proposal.confidence, 3),
        "parts": json.dumps(proposal.to_dict()),
    }


def store_proposal(db, file_id: int, values: dict) -> DocumentSplitProposal:
    """Insert or replace the proposal row for *file_id*."""
    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id).first()
    if row is None:
        row = DocumentSplitProposal(file_id=file_id)
        db.add(row)
    row.status = values["status"]
    row.page_count = values.get("page_count")
    row.part_count = values.get("part_count")
    row.confidence = values.get("confidence")
    row.parts = values.get("parts")
    row.detail = values.get("detail")
    row.detector_version = DETECTOR_VERSION
    from app.utils.attention_items import KIND_SPLIT, STATE_OBSOLETE, close_for_file, produce_split, safe_produce

    if row.status == STATUS_NEEDS_REVIEW and row.review is None:
        safe_produce("split", produce_split, db, file_id)  # one question per proposal (#1585)
    else:
        close_for_file(db, KIND_SPLIT, file_id, state=STATE_OBSOLETE)
    return row


SKIP_RETRY_SECONDS = 60


def _store_time_limit_skip(file_id: int) -> bool:
    """Store a ``skipped`` proposal for a file whose analysis ran past the task's time limit.

    Returns ``False`` when the row could not be written, so the caller can keep the file pending.
    """
    try:
        with SessionLocal() as db:
            store_proposal(db, file_id, {"status": STATUS_SKIPPED, "detail": "time_limit"})
            db.commit()
        logger.warning("Split dry run skipped file_id=%s: analysis ran past the time limit", file_id)
        return True
    except Exception:  # noqa: BLE001 - the database may be unreachable right now
        logger.error("Could not record time-limit skip for file_id=%s; retrying later", file_id, exc_info=True)
        return False


def queue_split_batch(countdown: int | None = None, **kwargs: Any) -> AsyncResult:
    """Queue a dry-run batch at backlog priority so new uploads on the same queue go first."""
    return scan_split_candidates.apply_async(
        kwargs=kwargs, priority=settings.corpus_backfill_task_priority, countdown=countdown
    )


@celery.task(name="scan_split_candidates", soft_time_limit=540, time_limit=600)
def scan_split_candidates(
    after_id: int = 0,
    batch_size: int = DEFAULT_BATCH_SIZE,
    owner_id: str | None = None,
    force: bool = False,
    chain: bool = True,
    skip_ids: list[int] | None = None,
) -> dict:
    """Analyse the next batch of PDFs after *after_id* and queue the following batch.

    Args:
        after_id: Only files with a larger id are analysed (resume point).
        batch_size: Files per batch (capped at ``MAX_BATCH_SIZE``).
        owner_id: Limit the run to one owner's files.
        force: Recompute proposals that are already stored for this detector version. Proposals a person
            judged or changed, and scans that are split already, are always kept.
        chain: Queue the next batch when this one is full.
        skip_ids: Files that ran past the time limit and still need their ``skipped`` row.
    """
    batch_size = max(1, min(int(batch_size), MAX_BATCH_SIZE))
    params = {"batch_size": batch_size, "owner_id": owner_id, "force": force, "chain": chain}
    for skip_id in skip_ids or []:
        if not _store_time_limit_skip(skip_id):
            # Keep the resume point until the skip is on record; try again shortly.
            queue_split_batch(countdown=SKIP_RETRY_SECONDS, after_id=after_id, skip_ids=skip_ids, **params)
            return {"after_id": after_id, "last_id": after_id, "counts": {}, "more": True, "deferred": True}
        after_id = max(after_id, skip_id)
    counts: dict[str, int] = {}
    last_id = after_id
    with SessionLocal() as db:
        query = db.query(FileRecord).filter(FileRecord.id > after_id, FileRecord.is_duplicate.is_(False))
        if owner_id:
            query = query.filter(FileRecord.owner_id == owner_id)
        records = query.order_by(FileRecord.id).limit(batch_size).all()
        done: set[int] = set()
        if records:
            # Never replace what a person judged or changed, or a scan that is being split.
            keep = protected_filter()
            if not force:
                keep = or_(keep, DocumentSplitProposal.detector_version == DETECTOR_VERSION)
            done = {
                fid
                for (fid,) in db.query(DocumentSplitProposal.file_id).filter(
                    DocumentSplitProposal.file_id.in_([r.id for r in records]), keep
                )
            }
        # Detach the loaded rows and end the read transaction: analysing a large scan can take minutes,
        # and an open transaction would be killed by Postgres' idle-in-transaction timeout.
        db.expunge_all()
        db.commit()
        timed_out = False
        current_id: int | None = None
        owner_ai: dict[tuple[str | None, int | None, str | None], bool] = {}
        try:
            for record in records:
                if record.id not in done and _is_pdf(record):
                    key = (
                        record.owner_id,
                        getattr(record, "source_integration_id", None),
                        getattr(record, "tribe_id", None),
                    )
                    if key not in owner_ai:
                        owner_ai[key] = ai_allowed_for(key[0], key[1], key[2], db=db)
                        db.commit()
                    current_id = record.id
                    values = analyse_file(record, owner_allows_ai=owner_ai[key])
                    current_id = None
                    store_proposal(db, record.id, values)
                    db.commit()
                    counts[values["status"]] = counts.get(values["status"], 0) + 1
                last_id = record.id
        except SoftTimeLimitExceeded:
            timed_out = True
            try:
                db.rollback()
            except Exception:  # noqa: BLE001 - the connection may already be gone
                logger.warning("Split dry run could not roll back after its time limit", exc_info=True)
            logger.warning("Split dry run hit its time limit after file_id=%s; resuming from there", last_id)
    pending_skips: list[int] = []
    if timed_out and current_id is not None and last_id == after_id:
        # A single file used the whole time budget. Record it as skipped so the chain moves on
        # instead of retrying the same file forever. If that write fails, the next batch retries it
        # before it moves the resume point past the file.
        if _store_time_limit_skip(current_id):
            counts[STATUS_SKIPPED] = counts.get(STATUS_SKIPPED, 0) + 1
            last_id = current_id
        else:
            pending_skips = [current_id]

    more = timed_out or len(records) == batch_size
    if chain and more:
        queue_split_batch(
            countdown=SKIP_RETRY_SECONDS if pending_skips else None,
            after_id=last_id,
            skip_ids=pending_skips or None,
            **params,
        )
    logger.info("Split dry run batch done: after_id=%s last_id=%s counts=%s more=%s", after_id, last_id, counts, more)
    return {"after_id": after_id, "last_id": last_id, "counts": counts, "more": more}


def _recalc_outcome(values: dict, old_ranges: list[tuple[int, int]]) -> str:
    """Say in one word what a recalculation brought: ``failed``, ``same``, ``no_ai`` or ``changed``."""
    detail = str(values.get("detail") or "")
    data = json.loads(values.get("parts") or "{}")
    if values["status"] in (STATUS_SKIPPED, STATUS_ERROR) or detail.startswith("ai_failed") or not ranges_of(data):
        return "failed"
    if ranges_of(data) == old_ranges:
        return "same"
    if data.get("decided_by") != "ai" and not detail.startswith("separator_"):
        return "no_ai"
    return "changed"


@celery.task(name="recalculate_split_proposal", soft_time_limit=540, time_limit=600)
def recalculate_split_proposal(file_id: int, token: str) -> dict:
    """Propose a new division for one scan because a person asked for it. No file changes.

    *token* names the request stored in the proposal; an answer to an outdated request is dropped. When the
    check fails, the division on record stays.
    """
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id).first()
        if record is None or row is None:
            return {"status": "missing", "file_id": file_id}
        data = load_data(row)
        if (data.get("recalc") or {}).get("token") != token:
            return {"status": "outdated", "file_id": file_id}
        old_ranges = ranges_of(data)
        hint = data["recalc"].get("hint")
        # Detach and end the transaction: reading a large scan can take minutes.
        db.expunge_all()
        db.commit()

    try:
        values = analyse_file(record, feedback=feedback_text(old_ranges, hint))
    except SoftTimeLimitExceeded:
        values = {"status": STATUS_ERROR, "detail": "time_limit"}
    except Exception as exc:  # noqa: BLE001 - the person must get an answer, the old division stays
        logger.warning("Split recalculation failed for file_id=%s: %s", file_id, type(exc).__name__)
        values = {"status": STATUS_ERROR, "detail": type(exc).__name__}

    outcome = _recalc_outcome(values, old_ranges)
    with SessionLocal() as db:
        row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id).with_for_update().first()
        data = load_data(row) if row is not None else {}
        if row is None or row.status in LOCKED_STATUSES or (data.get("recalc") or {}).get("token") != token:
            return {"status": "outdated", "file_id": file_id}
        answer = {"hint": hint, "outcome": outcome}
        if outcome in ("failed", "same"):
            data["recalc"] = answer
            row.parts = json.dumps(data)
        else:
            new = json.loads(values["parts"])
            page_count = int(values.get("page_count") or 0)
            # Keep every page left out before or now droppable, so the change can be undone.
            new["droppable"] = sorted(droppable_pages(data, page_count) | droppable_pages(new, page_count))
            new["recalc"] = answer
            row.review = row.reviewed_by = row.reviewed_at = None
            store_proposal(db, file_id, {**values, "parts": json.dumps(new)})
        db.commit()
    logger.info("Split recalculated: file_id=%s hint=%s outcome=%s", file_id, hint, outcome)
    return {"status": outcome, "file_id": file_id}
