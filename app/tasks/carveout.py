"""Carve-out dry run: whom is each document of the historical corpus for? (#1145 step 1)

A Tribe admin runs the recipient check (:mod:`app.utils.recipient_classifier`)
over **their own** documents against the Tribe's identity profiles. Results go
to ``recipient_classifications``; nothing else changes: no owner, share,
Tribe or destination. Other members' documents are never read, so private
documents of others cannot leak into the report.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord, RecipientClassification, RecipientProfile, UserProfile
from app.utils.recipient_classifier import CLASSIFIER_VERSION, Profile, classify, profile_from_row

logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 200
MAX_BATCH_SIZE = 1000
DELIVER_BATCH_SIZE = 50
# Pause between delivery batches so the copies do not crowd out new mail on the upload queue.
DELIVER_PAUSE_SECONDS = 30


def _document_type(record: FileRecord) -> str | None:
    try:
        data = json.loads(record.ai_metadata) if record.ai_metadata else {}
    except (TypeError, ValueError):
        return None
    value = data.get("document_type") if isinstance(data, dict) else None
    return str(value) if value else None


def _with_owner(db: Session, profiles: list[Profile], run_by: str) -> list[Profile]:
    """Add the documents' owner as a person when the Tribe has no profile for them.

    Without it, a letter addressed to the owner *and* one member looks as if it
    were only for the member and would be handed over without a review.
    """
    if any(profile.user_id == run_by for profile in profiles):
        return profiles
    name = db.query(UserProfile.display_name).filter(UserProfile.user_id == run_by).scalar()
    # A single word ("admin", a first name) matches too much text to be a signal.
    if not name or len(name.split()) < 2:
        logger.warning("Carve-out dry run without a profile for the documents' owner: joint letters are not recognised")
        return profiles
    return [*profiles, Profile(label=name, user_id=run_by, names=[name])]


def classify_batch(db: Session, tribe_id: str, run_by: str, after_id: int, batch_size: int) -> tuple[int, int]:
    """Classify the next documents of *run_by* after *after_id*; return ``(count, last_id)``."""
    profiles = [
        profile_from_row(row) for row in db.query(RecipientProfile).filter(RecipientProfile.tribe_id == tribe_id)
    ]
    profiles = _with_owner(db, profiles, run_by)
    records = (
        db.query(FileRecord)
        .filter(
            FileRecord.owner_id == run_by,
            FileRecord.id > after_id,
            FileRecord.is_duplicate.is_(False),
            # A stack scan that was split is represented by its parts.
            ~FileRecord.id.in_(select(FileRecord.split_parent_id).where(FileRecord.split_parent_id.isnot(None))),
        )
        .order_by(FileRecord.id)
        .limit(batch_size)
        .all()
    )
    last_id = after_id
    for record in records:
        last_id = record.id
        result = classify(record.ocr_text or "", profiles, _document_type(record))
        row = (
            db.query(RecipientClassification)
            .filter(RecipientClassification.file_id == record.id, RecipientClassification.tribe_id == tribe_id)
            .one_or_none()
        )
        if row is None:
            row = RecipientClassification(file_id=record.id, tribe_id=tribe_id, run_by=run_by)
            db.add(row)
        for key, value in result.to_values().items():
            setattr(row, key, value)
        row.run_by = run_by
    db.commit()
    return len(records), last_id


@celery.task(name="carveout_dry_run", soft_time_limit=540, time_limit=600)
def carveout_dry_run(tribe_id: str, run_by: str, after_id: int = 0, batch_size: int = DEFAULT_BATCH_SIZE) -> dict:
    """Classify one batch and queue the next one while documents remain.

    Idempotent: a rerun overwrites the stored results of the same documents.
    """
    batch_size = max(1, min(int(batch_size), MAX_BATCH_SIZE))
    with SessionLocal() as db:
        count, last_id = classify_batch(db, tribe_id, run_by, after_id, batch_size)
    more = count == batch_size
    if more:
        carveout_dry_run.apply_async(
            kwargs={"tribe_id": tribe_id, "run_by": run_by, "after_id": last_id, "batch_size": batch_size},
            priority=getattr(settings, "corpus_backfill_task_priority", None),
        )
    logger.info("Carve-out dry run batch: %d documents up to id %d", count, last_id)
    return {"count": count, "last_id": last_id, "more": more}


def report(db: Session, tribe_id: str, run_by: str) -> dict[str, Any]:
    """Return the dry run counts: per decision and category, and per person."""
    rows = (
        db.query(RecipientClassification)
        .filter(RecipientClassification.tribe_id == tribe_id, RecipientClassification.run_by == run_by)
        .all()
    )
    by_decision: Counter[str] = Counter()
    by_category: dict[str, Counter[str]] = {}
    per_person: dict[str, Counter[str]] = {}
    for row in rows:
        by_decision[row.decision] += 1
        by_category.setdefault(row.category, Counter())[row.decision] += 1
        try:
            people = json.loads(row.recipients or "[]")
        except ValueError:
            people = []
        for person in people:
            per_person.setdefault(str(person), Counter())[row.decision] += 1
    return {
        "classifier_version": CLASSIFIER_VERSION,
        "total": len(rows),
        "by_decision": dict(by_decision),
        "by_category": {cat: dict(counts) for cat, counts in sorted(by_category.items())},
        "per_person": {person: dict(counts) for person, counts in sorted(per_person.items())},
    }


@celery.task(name="carveout_deliver", soft_time_limit=540, time_limit=600)
def carveout_deliver(tribe_id: str, run_by: str, after_id: int = 0) -> dict:
    """Deliver copies of decided documents in batches (#1145).

    Resumable through *after_id* and idempotent: a copy that is already on
    record for a person and destination is never queued again.
    """
    from app.utils.carveout_delivery import deliver_batch

    with SessionLocal() as db:
        result = deliver_batch(db, tribe_id, run_by, after_id, DELIVER_BATCH_SIZE)
    result["more"] = result["count"] == DELIVER_BATCH_SIZE
    if result["more"]:
        carveout_deliver.apply_async(
            kwargs={"tribe_id": tribe_id, "run_by": run_by, "after_id": result["last_id"]},
            countdown=DELIVER_PAUSE_SECONDS,
            priority=getattr(settings, "corpus_backfill_task_priority", None),
        )
    logger.info("Carve-out delivery batch: %d documents, %d copies queued", result["count"], result["queued"])
    return result
