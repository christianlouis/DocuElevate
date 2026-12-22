"""Review the carve-out dry run and deliver copies to each person's storage (#1145).

The admin confirms or corrects whom each document is for. "Deliver copies"
then adds each person as a delivery recipient of the document and queues one
upload per person and destination. Owner, Tribe, privacy flag, shares and the
original's location never change: the person gets a **copy**.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models import (
    CarveoutDelivery,
    DocumentRecipient,
    FileDestinationLink,
    FileProcessingStep,
    FileRecord,
    IntegrationDirection,
    RecipientClassification,
    TribeMembership,
    UserIntegration,
)
from app.utils.project_delivery import everyday_destinations

logger = logging.getLogger(__name__)

REASON_CARVEOUT = "carveout"
SENSITIVE_CATEGORIES = frozenset({"health", "finance"})
QUEUED = "queued"
QUEUE_FAILED = "queue_failed"
WITHDRAWN = "withdrawn"


def _people(value: str | None) -> list[str]:
    try:
        data = json.loads(value or "[]")
    except ValueError:
        return []
    return [str(p) for p in data if isinstance(p, str)] if isinstance(data, list) else []


def members(db: Session, tribe_id: str) -> set[str]:
    """Current members of *tribe_id*."""
    return {row.user_id for row in db.query(TribeMembership.user_id).filter(TribeMembership.tribe_id == tribe_id)}


def decided_people(row: RecipientClassification) -> list[str] | None:
    """Whom a document goes to: the admin's decision, else an ``auto`` result, else ``None`` (undecided)."""
    if row.confirmed_recipients is not None:
        return _people(row.confirmed_recipients)
    if row.decision == "auto":
        return _people(row.recipients)
    return None


def confirm(db: Session, rows: list[RecipientClassification], people: list[str], actor: str) -> int:
    """Store *people* as the decision for *rows* (``[]`` means "not for anyone else"). The caller commits."""
    value = json.dumps(sorted(dict.fromkeys(people)))
    now = datetime.now(timezone.utc)
    for row in rows:
        row.confirmed_recipients = value
        row.confirmed_by = actor
        row.confirmed_at = now
    return len(rows)


def _destinations(db: Session, user_id: str) -> list[int]:
    return [
        row.id
        for row in db.query(UserIntegration.id).filter(
            UserIntegration.owner_id == user_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.is_active.is_(True),
            everyday_destinations(),
        )
    ]


def deliver_batch(db: Session, tribe_id: str, run_by: str, after_id: int, batch_size: int) -> dict[str, Any]:
    """Queue the copies of the next *batch_size* documents after *after_id*.

    Idempotent: a person and destination that already have a row for the file
    get nothing new. A row whose queueing failed is queued again.

    Returns:
        ``count`` (documents looked at), ``last_id`` and ``queued`` (uploads queued).
    """
    from app.tasks.upload_to_user_integration import upload_to_user_integration
    from app.utils.tribe_inbox import add_recipient

    rows = (
        db.query(RecipientClassification, FileRecord)
        .join(FileRecord, FileRecord.id == RecipientClassification.file_id)
        .filter(
            RecipientClassification.tribe_id == tribe_id,
            RecipientClassification.run_by == run_by,
            FileRecord.owner_id == run_by,
            FileRecord.id > after_id,
        )
        .order_by(FileRecord.id)
        .limit(batch_size)
        .all()
    )
    current = members(db, tribe_id)
    destinations: dict[str, list[int]] = {}
    pending: list[tuple[int, str, int, int]] = []  # (delivery id, path, destination id, file id)
    last_id = after_id
    for row, record in rows:
        last_id = record.id
        people = [p for p in (decided_people(row) or []) if p != run_by and p in current]
        path = record.processed_file_path
        if not people or not path or not os.path.isfile(path):
            continue
        for person in people:
            add_recipient(db, record.id, person, tribe_id, REASON_CARVEOUT, None)
            if person not in destinations:
                destinations[person] = _destinations(db, person)
            for destination_id in destinations[person]:
                delivery = (
                    db.query(CarveoutDelivery)
                    .filter_by(file_id=record.id, user_id=person, destination_id=destination_id)
                    .one_or_none()
                )
                if delivery is None:
                    delivery = CarveoutDelivery(
                        tribe_id=tribe_id,
                        run_by=run_by,
                        file_id=record.id,
                        user_id=person,
                        destination_id=destination_id,
                        status=QUEUED,
                    )
                    db.add(delivery)
                elif delivery.status != QUEUE_FAILED:
                    continue
                delivery.status = QUEUED
                db.flush()
                pending.append((delivery.id, path, destination_id, record.id))
    db.commit()
    queued = 0
    for delivery_id, path, destination_id, file_id in pending:
        try:
            upload_to_user_integration.delay(path, destination_id, file_id)
            queued += 1
        except Exception as exc:  # noqa: BLE001 - the row stays and the next run tries again
            logger.warning("Could not queue carve-out copy for file_id=%s: %s", file_id, type(exc).__name__)
            db.query(CarveoutDelivery).filter_by(id=delivery_id).update({"status": QUEUE_FAILED})
    db.commit()
    return {"count": len(rows), "last_id": last_id, "queued": queued}


def _state(delivery: CarveoutDelivery, step: FileProcessingStep | None) -> tuple[str, str | None]:
    if delivery.status == WITHDRAWN:
        return "withdrawn", None
    if delivery.status == QUEUE_FAILED:
        return "failed", "queue_failed"
    if step is None:
        return "waiting", None
    if step.status == "success":
        return "delivered", None
    if step.status == "skipped":
        return "skipped", None  # the person's own rule keeps this kind of document out (#1605)
    if step.status == "failure":
        return "failed", (step.error_message or "")[:300] or None
    return "waiting", None


def delivery_rows(db: Session, tribe_id: str, run_by: str, limit: int | None = None) -> list[dict[str, Any]]:
    """Every copy of *run_by*'s carve-out with its live state, newest first."""
    query = (
        db.query(CarveoutDelivery, FileRecord)
        .join(FileRecord, FileRecord.id == CarveoutDelivery.file_id)
        .filter(CarveoutDelivery.tribe_id == tribe_id, CarveoutDelivery.run_by == run_by, FileRecord.owner_id == run_by)
        .order_by(CarveoutDelivery.id.desc())
    )
    if limit:
        query = query.limit(limit)
    pairs = query.all()
    file_ids = {d.file_id for d, _ in pairs}
    steps = {
        (s.file_id, s.step_name): s
        for s in db.query(FileProcessingStep).filter(
            FileProcessingStep.file_id.in_(file_ids),
            FileProcessingStep.step_name.like("upload\\_to\\_user\\_integration\\_%", escape="\\"),
        )
    }
    links = {
        (link.file_id, link.destination): link.url
        for link in db.query(FileDestinationLink).filter(FileDestinationLink.file_id.in_(file_ids))
    }
    names = {
        row.id: row.name
        for row in db.query(UserIntegration.id, UserIntegration.name).filter(
            UserIntegration.id.in_({d.destination_id for d, _ in pairs})
        )
    }
    result = []
    for delivery, record in pairs:
        step_name = f"upload_to_user_integration_{delivery.destination_id}"
        state, error = _state(delivery, steps.get((delivery.file_id, step_name)))
        result.append(
            {
                "id": delivery.id,
                "file_id": record.id,
                "title": record.document_title or record.original_filename,
                "person": delivery.user_id,
                "destination": names.get(delivery.destination_id) or f"#{delivery.destination_id}",
                "state": state,
                "error": error,
                "location": links.get((delivery.file_id, f"user_integration_{delivery.destination_id}")),
            }
        )
    return result


def delivery_report(db: Session, tribe_id: str, run_by: str) -> dict[str, Any]:
    """Per person: delivered, waiting, failed and withdrawn copies, plus the latest rows."""
    rows = delivery_rows(db, tribe_id, run_by)
    per_person: dict[str, Counter[str]] = {}
    for row in rows:
        per_person.setdefault(row["person"], Counter())[row["state"]] += 1
    undecided = sum(
        1
        for row in db.query(RecipientClassification)
        .join(FileRecord, FileRecord.id == RecipientClassification.file_id)
        .filter(
            RecipientClassification.tribe_id == tribe_id,
            RecipientClassification.run_by == run_by,
            FileRecord.owner_id == run_by,
            RecipientClassification.decision != "unmatched",
        )
        if decided_people(row) is None
    )
    return {
        "per_person": {person: dict(counts) for person, counts in sorted(per_person.items())},
        "undecided": undecided,
        "rows": rows[:200],
    }


def report_csv(rows: list[dict[str, Any]]) -> str:
    """The delivery rows as CSV text."""
    buffer = io.StringIO()
    fields = ["file_id", "title", "person", "destination", "state", "error", "location"]
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        # Keep spreadsheet programs from running a title as a formula.
        safe = {k: (f"'{v}" if isinstance(v, str) and v[:1] in "=+-@" else v) for k, v in row.items()}
        writer.writerow(safe)
    return buffer.getvalue()


def withdraw(db: Session, delivery: CarveoutDelivery) -> None:
    """Mark a copy as withdrawn and stop further copies to that person. Nothing is deleted. The caller commits."""
    delivery.status = WITHDRAWN
    delivery.withdrawn_at = datetime.now(timezone.utc)
    active = (
        db.query(CarveoutDelivery.id)
        .filter(
            CarveoutDelivery.file_id == delivery.file_id,
            CarveoutDelivery.user_id == delivery.user_id,
            CarveoutDelivery.status != WITHDRAWN,
            CarveoutDelivery.id != delivery.id,
        )
        .first()
    )
    if active is None:
        db.query(DocumentRecipient).filter(
            DocumentRecipient.file_id == delivery.file_id,
            DocumentRecipient.user_id == delivery.user_id,
            DocumentRecipient.reason == REASON_CARVEOUT,
        ).delete(synchronize_session=False)
