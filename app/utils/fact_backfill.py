"""Look for dates in older documents (#1528), on request and knowingly.

Documents processed before document facts existed have none. A user starts a run for a period; first they see how
many documents it covers and roughly how many tokens it uses. The run asks the model **only** for facts with a
lean prompt at the lowest quality level, from the OCR text already stored. Metadata and filenames of the
documents are never changed. Each document is checked once (``files.facts_checked_at``).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from collections.abc import Iterator
from itertools import islice
from typing import Any

from sqlalchemy.orm import Query, Session

from app.models import DocumentFact, FactBackfillJob, FileRecord
from app.utils.ai_consent import ai_enabled_file_condition, ai_enabled_for_file, ai_owner_scope
from app.utils.ai_quality import levels, model_for
from app.utils.ai_training import ai_file_scope
from app.utils.deadline_rules import settle_if_enabled
from app.utils.document_facts import facts_allowed, parse_facts, replace_ai_facts
from app.utils.metadata_prompt import deadline_sentence
from app.utils.user_ai import build_user_provider, effective_ai_config

logger = logging.getLogger(__name__)

#: Text sent to the model per document. Dates and amounts sit in the first pages of a letter.
MAX_INPUT_CHARS = 6000
#: Rough size of the instructions and the answer in tokens, for the estimate.
PROMPT_TOKENS = 450
#: Documents per worker batch; the batch queues the next one itself.
BATCH_SIZE = 10
#: Default period: documents of the last twelve months.
DEFAULT_DAYS = 365

FACTS_SYSTEM_PROMPT = "You read letters and list only the dates and payments they state. You never invent facts."


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        value = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _base_query(db: Session, owner_id: str | None, since: dt.date, max_file_id: int | None = None) -> Query:
    start = dt.datetime.combine(since, dt.time.min, tzinfo=dt.timezone.utc)
    query = db.query(FileRecord).filter(
        FileRecord.owner_id.is_(None) if owner_id is None else FileRecord.owner_id == owner_id,
        FileRecord.created_at >= start,
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        FileRecord.ocr_text.isnot(None),
        FileRecord.ocr_text != "",
        FileRecord.facts_checked_at.is_(None),
        ~db.query(DocumentFact.id).filter(DocumentFact.file_id == FileRecord.id).exists(),
        ai_enabled_file_condition(db),
    )
    if max_file_id is not None:
        query = query.filter(FileRecord.id <= max_file_id)
    return query


def iter_candidates(
    db: Session, owner_id: str | None, since: dt.date, *, after_id: int = 0, max_file_id: int | None = None
) -> Iterator[FileRecord]:
    """Yield the owner's documents that may get facts, oldest id first.

    A candidate has stored text, no facts yet, was never checked by a run, may go to AI, and is not advertising
    or a newsletter.
    """
    query = _base_query(db, owner_id, since, max_file_id).filter(FileRecord.id > after_id)
    for record in query.order_by(FileRecord.id).yield_per(200):
        if facts_allowed(_metadata(record)):
            yield record


def estimate(db: Session, owner_id: str | None, since: dt.date) -> dict[str, Any]:
    """Return how many documents a run would handle and roughly how many tokens it would use."""
    documents = 0
    chars = 0
    max_file_id = 0
    for record in iter_candidates(db, owner_id, since):
        documents += 1
        chars += min(len(record.ocr_text or ""), MAX_INPUT_CHARS)
        max_file_id = record.id
    return {
        "since": since.isoformat(),
        "documents": documents,
        "approx_tokens": chars // 4 + documents * PROMPT_TOKENS,
        "max_file_id": max_file_id,
        "level": next(iter(levels())),
    }


def build_facts_messages(text: str, document_date: str | None) -> list[dict[str, str]]:
    """Return the chat messages that ask only for the facts of one document."""
    dated = f"The document is dated {document_date}. " if document_date else ""
    prompt = (
        f"{dated}List the things the reader must do or know by a date. Answer with JSON only: "
        '{"facts": [...]}. Each entry is an object with "kind" (one of payment_due, deadline, appointment, '
        'contract_end, cancel_by, price_change), "due_date" (YYYY-MM-DD, may be null only for payment_due without '
        'a date), "amount_cents" (integer, for payments and prices) with "currency" (ISO 4217), "payee", "iban", '
        '"payment_reference", "label" (one short line in the document\'s language), "evidence" (the sentence from '
        'the document, max 300 characters) and "confidence" (0-100). An empty list is the normal case. '
        "Only include facts the text states. "
        f"{deadline_sentence()}"
        "Never invent a date or an IBAN. Advertising and newsletters have no facts.\n\n"
        f"Document text:\n{text[:MAX_INPUT_CHARS]}"
    )
    return [{"role": "system", "content": FACTS_SYSTEM_PROMPT}, {"role": "user", "content": prompt}]


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def parse_answer(answer: str | None, metadata: dict[str, Any] | None = None, text: str = "") -> list[dict[str, Any]]:
    """Return the validated facts of a model answer; anything unreadable gives an empty list."""
    match = _JSON_RE.search(answer or "")
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    return parse_facts(settle_if_enabled(data.get("facts"), metadata or {}, text))


def facts_for(record: FileRecord) -> list[dict[str, Any]] | None:
    """Ask the model for the facts of *record*; ``None`` when AI may not be used for it."""
    if not (record.ocr_text or "").strip() or not ai_enabled_for_file(record.id):
        return None
    metadata = _metadata(record)
    own = effective_ai_config(record.owner_id, tribe_id=record.tribe_id)
    with ai_owner_scope(record.owner_id), ai_file_scope(record.id):
        if own:
            provider, model = build_user_provider(own), own["model"]
        else:
            from app.utils.ai_provider import instance_provider

            # The lowest configured level; a run is never raised to a better model.
            provider, model = instance_provider(), model_for(next(iter(levels())))
        answer = provider.chat_completion(
            messages=build_facts_messages(record.ocr_text, metadata.get("document_date")), model=model, temperature=0
        )
    return parse_answer(answer, metadata, record.ocr_text)


def check_document(db: Session, record: FileRecord, now: dt.datetime | None = None) -> int:
    """Look for facts in one document, store them and mark it checked; return how many were added.

    Idempotent: a document that has facts or was checked before is left alone.
    """
    if record.facts_checked_at is not None:
        return 0
    if db.query(DocumentFact.id).filter(DocumentFact.file_id == record.id).first() is not None:
        record.facts_checked_at = now or dt.datetime.now(dt.timezone.utc)
        return 0
    facts = facts_for(record)
    added = replace_ai_facts(db, record, facts) if facts else 0
    record.facts_checked_at = now or dt.datetime.now(dt.timezone.utc)
    return added


def open_job(db: Session, owner_id: str | None) -> FactBackfillJob | None:
    """Return the owner's newest run that is not done, if any."""
    query = db.query(FactBackfillJob).filter(
        FactBackfillJob.owner_id.is_(None) if owner_id is None else FactBackfillJob.owner_id == owner_id,
        FactBackfillJob.status != "done",
    )
    return query.order_by(FactBackfillJob.id.desc()).first()


def latest_job(db: Session, owner_id: str | None) -> FactBackfillJob | None:
    """Return the owner's newest run."""
    query = db.query(FactBackfillJob).filter(
        FactBackfillJob.owner_id.is_(None) if owner_id is None else FactBackfillJob.owner_id == owner_id
    )
    return query.order_by(FactBackfillJob.id.desc()).first()


def job_to_dict(job: FactBackfillJob | None) -> dict[str, Any] | None:
    """Return the JSON shape of a run for the account page."""
    if job is None:
        return None
    return {
        "id": job.id,
        "since": job.since.isoformat(),
        "status": job.status,
        "total": job.total,
        "processed": job.processed,
        "facts_found": job.facts_found,
    }


def start_job(db: Session, owner_id: str | None, since: dt.date) -> FactBackfillJob:
    """Create a run for *since*, or return the run that is already open. The caller queues the first batch."""
    existing = open_job(db, owner_id)
    if existing is not None:
        if existing.status == "stopped":
            existing.status = "running"
            db.commit()
        return existing
    numbers = estimate(db, owner_id, since)
    job = FactBackfillJob(
        owner_id=owner_id,
        since=since,
        max_file_id=numbers["max_file_id"],
        total=numbers["documents"],
        status="running" if numbers["documents"] else "done",
    )
    db.add(job)
    db.commit()
    return job


def run_batch(db: Session, job_id: int, batch_size: int = BATCH_SIZE) -> bool:
    """Handle the next documents of a run; return whether another batch should follow.

    The run's status is read again before every document, so a stop takes effect within one document.
    """
    job = db.get(FactBackfillJob, job_id)
    if job is None or job.status != "running":
        return False
    # Read the batch first: committing while a server-side cursor is open would break it.
    candidates = iter_candidates(db, job.owner_id, job.since, after_id=job.last_file_id, max_file_id=job.max_file_id)
    records = list(islice(candidates, batch_size))
    for record in records:
        db.refresh(job)
        if job.status != "running":
            return False
        try:
            job.facts_found += check_document(db, record)
        except Exception as exc:  # noqa: BLE001 - one bad document must not stop the run
            logger.warning("Facts backfill: file %s failed (%s)", record.id, type(exc).__name__)
            db.rollback()
            job = db.get(FactBackfillJob, job_id)
            if job is None:
                return False
        job.last_file_id = record.id
        job.processed += 1
        db.commit()
    if len(records) == batch_size:
        return True
    job.status = "done"
    db.commit()
    return False
