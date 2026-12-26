"""Start the split of one scan that a person approved (#1355).

Two ways lead here: the split page, where the parts can be changed first, and the answer "Split is right" to the open
question about a scan. The answer waits :data:`HOLD` before the first part is written, because a part that was filed or
delivered cannot be fetched back. Until then :func:`cancel_split` puts the proposal back as it was.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models import DocumentSplitProposal, FileRecord
from app.utils.split_edit import LOCKED_STATUSES, load_data

logger = logging.getLogger(__name__)

#: How long an answered question can be taken back before the scan is split.
HOLD = timedelta(seconds=60)
#: The way back closes this much earlier, so that clocks which differ a little cannot open both ways at once.
_MARGIN = timedelta(seconds=5)
STATUS_APPLYING = "applying"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def start_split(
    db: Session,
    row: DocumentSplitProposal,
    record: FileRecord,
    actor: str | None,
    *,
    hold: bool = False,
    people: list[list[str]] | None = None,
) -> dict[str, Any] | None:
    """Move the proposal *row* on to ``applying``; ``None`` when the scan is being split already.

    With *hold* the split can be taken back for a moment; the returned ``token`` then names this request. *people* says
    for every part whom it is addressed to, as the owner confirmed it. The caller commits and calls :func:`queue_split` with the result.
    """
    db.flush()  # before the UPDATE below, or the commit would write the old status over it
    data = load_data(row)
    data.pop("apply_failed", None)
    data.pop("recalc", None)
    ingest: dict[str, Any] = {
        "manual": True,
        "owner_id": record.owner_id,
        "source_integration_id": record.source_integration_id,
        "parts": [],
    }
    if people and any(people):
        ingest["people"] = people
    if hold:
        ingest |= {"token": uuid.uuid4().hex, "hold_until": (_now() + HOLD).isoformat(), "before": row.status}
    data["ingest"] = ingest
    # Only one request may move the proposal on, so the scan is split once.
    changed = (
        db.query(DocumentSplitProposal)
        .filter(DocumentSplitProposal.id == row.id, DocumentSplitProposal.status.notin_(LOCKED_STATUSES))
        .update(
            {
                DocumentSplitProposal.status: STATUS_APPLYING,
                DocumentSplitProposal.parts: json.dumps(data),
                DocumentSplitProposal.review: "correct",
                DocumentSplitProposal.reviewed_by: actor,
                DocumentSplitProposal.reviewed_at: _now(),
            },
            synchronize_session=False,
        )
    )
    db.expire(row)
    return ingest if changed else None


def queue_split(file_id: int, ingest: dict[str, Any]) -> None:
    """Hand the started split to a worker, after the time to take it back. Call it after the commit."""
    from app.tasks.split_on_ingest import split_incoming_document

    token = ingest.get("token")
    try:
        if token:
            split_incoming_document.apply_async(
                args=(file_id,), kwargs={"token": token}, countdown=int(HOLD.total_seconds())
            )
        else:
            split_incoming_document.delay(file_id)
    except Exception as exc:  # noqa: BLE001 - the request is stored; resume_stalled_splits picks it up
        logger.warning("Could not queue the split of file_id=%s yet: %s", file_id, type(exc).__name__)


def undo_seconds() -> int:
    """How long a page may offer to take a started split back."""
    return int((HOLD - _MARGIN).total_seconds())


def seconds_left(hold_until: Any) -> float:
    """How long the split still waits; 0 or less when it may start."""
    try:
        return (datetime.fromisoformat(str(hold_until)) - _now()).total_seconds()
    except ValueError:
        return 0.0


def can_cancel(hold_until: Any) -> bool:
    """Whether a split that waits until *hold_until* can still be taken back."""
    return seconds_left(hold_until) > _MARGIN.total_seconds()


def cancel_split(row: DocumentSplitProposal) -> bool:
    """Put the proposal back as it was before the answer, while the split still waits. The caller commits.

    The caller holds the lock on *row*.
    """
    data = load_data(row)
    ingest = data.get("ingest") or {}
    if row.status != STATUS_APPLYING or ingest.get("parts") or not can_cancel(ingest.get("hold_until")):
        return False
    row.status = ingest["before"]
    del data["ingest"]
    row.parts = json.dumps(data)
    return True
