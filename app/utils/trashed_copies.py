"""Delete a document at the storages too, and bring its copies back when it leaves the trash.

Deleting asks "everywhere or only here?". "Everywhere" leaves one :class:`~app.models.TrashedCopy` per destination,
and a worker carries them out (:mod:`app.tasks.trashed_copies`). Only destinations of the owner of the document are
touched: a copy that somebody else received belongs to them.
"""

from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import case, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import (
    FileDestinationLink,
    FileProcessingStep,
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    TrashedCopy,
    UserIntegration,
)
from app.services.document_places import PROVIDER_NAMES
from app.utils.agent_sidecar import sidecar_name
from app.utils.box_client import bound_credentials
from app.utils.copy_removal import KEPT_BLOCKED, KEPT_SHARED, PLACES, CopyKept, DeliveredCopy, Place
from app.utils.encryption import decrypt_value
from app.utils.folder_template import resolve_destination_config
from app.utils.network import find_blocked_integration_host
from app.utils.trash import with_trashed

logger = logging.getLogger(__name__)

GONE, BACK = "gone", "back"

OPEN = "open"
WORKING = "working"
REMOVED = "removed"
MISSING = "missing"
KEPT = "kept"
RETURNED = "returned"
FAILED = "failed"

#: A worker that has not finished after this time was stopped.
STALE_AFTER = timedelta(minutes=10)
#: Seconds between deleting and the first look at the storages; "Undo" is offered for 12 of them.
UNDO_SECONDS = 20
#: Until then a document is not deleted for good while its copies are still being deleted.
PENDING_FOR = timedelta(days=1)

_STEP = "upload_to_"
_OWN_STEP = "user_integration_"
_DELIVERED = ("success", "warning")


@dataclass
class Places:
    """Where the copies of some documents are.

    Attributes:
        removable: The owner's destinations a copy can be deleted from, by id.
        by_file: The same, for each document.
        staying: Names of the owner's storages where a copy stays, whatever is chosen.
        others: Somebody else has a copy too.
    """

    removable: dict[int, UserIntegration] = field(default_factory=dict)
    by_file: dict[int, list[int]] = field(default_factory=lambda: defaultdict(list))
    staying: list[str] = field(default_factory=list)
    others: bool = False

    @property
    def names(self) -> list[str]:
        """The names of the removable destinations, each once."""
        return list(dict.fromkeys(str(row.name) for row in self.removable.values()))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _chunks(ids: Sequence[int], size: int = 500) -> Iterable[Sequence[int]]:
    return (ids[start : start + size] for start in range(0, len(ids), size))


def find_places(db: Session, records: Sequence[FileRecord]) -> Places:
    """Tell where the documents in *records* were filed."""
    owners = {int(record.id): record.owner_id for record in records}
    steps: list[tuple[int, str]] = []
    for ids in _chunks(list(owners)):
        steps += [
            (int(file_id), name.removeprefix(_STEP))
            for file_id, name in db.query(FileProcessingStep.file_id, FileProcessingStep.step_name)
            .filter(
                FileProcessingStep.file_id.in_(ids),
                FileProcessingStep.step_name.startswith(_STEP, autoescape=True),
                FileProcessingStep.status.in_(_DELIVERED),
            )
            .order_by(FileProcessingStep.id)
        ]
    rows = {
        int(row.id): row
        for row in db.query(UserIntegration).filter(UserIntegration.direction == IntegrationDirection.DESTINATION)
    }
    found = Places()
    staying: dict[str, None] = {}
    for file_id, key in steps:
        number = key.removeprefix(_OWN_STEP)
        if key.startswith(_OWN_STEP):
            named = [rows[int(number)]] if number.isdigit() and int(number) in rows else []
            if not named:
                continue  # the destination was removed, nobody can say where that was
        else:
            # Before there were personal destinations, deliveries were recorded by the kind of storage only.
            named = [
                row
                for row in rows.values()
                if row.owner_id == owners[file_id] and str(row.integration_type).lower() == key
            ]
            if not named and key.upper() in PROVIDER_NAMES:
                staying[PROVIDER_NAMES[key.upper()]] = None
        for row in named:
            if row.owner_id != owners[file_id]:
                found.others = found.others or owners[file_id] is not None
            elif row.integration_type in PLACES and row.is_active:
                found.removable[int(row.id)] = row
                if int(row.id) not in found.by_file[file_id]:
                    found.by_file[file_id].append(int(row.id))
            elif row.integration_type != IntegrationType.VECTOR_DATABASE:
                staying[str(row.name)] = None
    found.staying = list(staying)
    return found


def request_removal(db: Session, records: Sequence[FileRecord]) -> list[int]:
    """Note that the copies of *records* are to be deleted. Does not commit; returns the ids for :func:`queue`."""
    places = find_places(db, records)
    known = {
        (int(row.file_id), int(row.integration_id)): row
        for ids in _chunks([int(record.id) for record in records])
        for row in db.query(TrashedCopy).filter(TrashedCopy.file_id.in_(ids))
    }
    for file_id, numbers in places.by_file.items():
        for number in numbers:
            row = known.get((file_id, number))
            if row is None:
                row = TrashedCopy(file_id=file_id, integration_id=number, state=OPEN)
                db.add(row)
            elif row.wanted == GONE and row.state == REMOVED:
                continue
            elif row.state != WORKING:  # a worker notices the new wish when it is done
                row.state = OPEN
            row.wanted = GONE
            row.reason = None
            row.label = str(places.removable[number].name)[:255]
            row.updated_at = _now()
    return list(places.by_file)


def request_return(db: Session, file_ids: Sequence[int]) -> list[int]:
    """Note that the copies of restored documents are to come back. Does not commit; returns the ids for ``queue``."""
    wanted: set[int] = set()
    for ids in _chunks(file_ids):
        rows = db.query(TrashedCopy).filter(TrashedCopy.file_id.in_(ids), TrashedCopy.wanted == GONE)
        wanted.update(int(row.file_id) for row in rows)
        rows.update(
            {
                TrashedCopy.wanted: BACK,
                TrashedCopy.state: case((TrashedCopy.state == WORKING, WORKING), else_=OPEN),
                TrashedCopy.updated_at: _now(),
            },
            synchronize_session=False,
        )
    return sorted(wanted)


def queue(file_ids: Iterable[int], *, wait: int = 0) -> None:
    """Hand the copies of these documents to a worker. The daily clean-up of the trash repeats what got lost.

    With *wait* the worker starts that many seconds later, so that "Undo" right after deleting leaves the storages alone.
    """
    from app.tasks.trashed_copies import settle_trashed_copies

    for file_id in file_ids:
        try:
            settle_trashed_copies.apply_async((file_id,), countdown=wait)
        except Exception as exc:  # noqa: BLE001 - the document itself is deleted or restored already
            logger.warning("Could not queue the copies of file %s: %s", file_id, type(exc).__name__)


def queue_stuck(db: Session) -> int:
    """Queue again what no worker finished. Returns the number of documents."""
    ids = [
        int(file_id)
        for (file_id,) in db.query(TrashedCopy.file_id)
        .filter(TrashedCopy.state.in_((OPEN, WORKING)), TrashedCopy.updated_at < _now() - timedelta(hours=6))
        .distinct()
        .limit(1000)
    ]
    queue(ids)
    return len(ids)


def pending(db: Session, file_ids: Sequence[int]) -> set[int]:
    """Return the documents whose copies are still being deleted."""
    found: set[int] = set()
    for ids in _chunks(file_ids):
        rows = db.query(TrashedCopy.file_id).filter(
            TrashedCopy.file_id.in_(ids),
            TrashedCopy.state.in_((OPEN, WORKING)),
            TrashedCopy.updated_at > _now() - PENDING_FOR,
        )
        found.update(int(file_id) for (file_id,) in rows)
    return found


def copies_in_trash(db: Session, records: Sequence[FileRecord]) -> dict[int, dict[str, Any]]:
    """For the trash page: what happened to the copies of each document, and whether some can still be deleted."""
    places = find_places(db, records)
    rows: dict[int, list[TrashedCopy]] = defaultdict(list)
    for ids in _chunks([int(record.id) for record in records]):
        for row in db.query(TrashedCopy).filter(TrashedCopy.file_id.in_(ids)).order_by(TrashedCopy.id):
            rows[int(row.file_id)].append(row)
    result = {}
    for record in records:
        file_id = int(record.id)
        shown = [row for row in rows[file_id] if row.wanted == GONE]
        settled = {int(row.integration_id) for row in shown if row.state != FAILED}
        left = [number for number in places.by_file.get(file_id, []) if number not in settled]
        result[file_id] = {
            "copies": [{"place": row.label, "state": row.state, "reason": row.reason} for row in shown],
            "copies_left": [str(places.removable[number].name) for number in left],
        }
    return result


# ------------------------------------------------------------------------------------------------- in the worker


def _is_shared(db: Session, record: FileRecord, integration: UserIntegration, name: str, link: str | None) -> bool:
    """Tell whether a document that is not in the trash uses the same copy."""
    destination = f"{_OWN_STEP}{integration.id}"
    # A complete rescan is a new version of the same document in Paperless. The scan it replaces does not count.
    others = db.query(FileRecord.id, FileRecord.processed_file_path).filter(
        FileRecord.id != record.id,
        or_(FileRecord.superseded_by_id.is_(None), FileRecord.superseded_by_id != record.id),
    )
    if link and integration.integration_type != IntegrationType.NEXTCLOUD:  # Nextcloud links name only the folder
        same = others.join(FileDestinationLink, FileDestinationLink.file_id == FileRecord.id).filter(
            FileDestinationLink.destination == destination, FileDestinationLink.url == link
        )
        if same.first() is not None:
            return True
    if integration.integration_type in (IntegrationType.NOTION, IntegrationType.GOOGLE_DRIVE):
        return False  # every delivery makes a page or a file of its own there
    named = others.join(FileProcessingStep, FileProcessingStep.file_id == FileRecord.id).filter(
        FileProcessingStep.step_name.in_(
            (f"{_STEP}{destination}", f"{_STEP}{str(integration.integration_type).lower()}")
        ),
        FileProcessingStep.status.in_(_DELIVERED),
        FileRecord.processed_file_path.endswith(name, autoescape=True),
    )
    return any(os.path.basename(str(path)) == name for _id, path in named)


@dataclass
class _Job:
    place: Place
    copy: DeliveredCopy
    record: FileRecord
    integration_id: int


def describe_copy(db: Session, record: FileRecord, integration_id: int) -> DeliveredCopy | None:
    """Tell what is known about the copy of *record* at one destination, or ``None`` when it has no file."""
    path = str(record.processed_file_path or record.local_filename or "")
    name = os.path.basename(path)
    if not name:
        return None
    local = Path(path) if os.path.isabs(path) else Path(settings.workdir) / path
    link = (
        db.query(FileDestinationLink.url)
        .filter_by(file_id=record.id, destination=f"{_OWN_STEP}{integration_id}")
        .scalar()
    )
    companion = (
        db.query(FileProcessingStep.id)
        .filter_by(file_id=record.id, step_name=f"agent_sidecar_{integration_id}", status="success")
        .first()
    )
    return DeliveredCopy(name, local, link, record.ai_metadata, sidecar_name(name) if companion else None)


def reach(integration: UserIntegration, record: FileRecord | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the settings for *record* and the credentials of a destination.

    Without a record the placeholders of a folder stay empty; the address and the access do not need them.

    Raises:
        CopyKept: When its address is not allowed.
    """
    itype = str(integration.integration_type)
    cfg = resolve_destination_config(itype, json.loads(str(integration.config or "{}")), record)
    if find_blocked_integration_host(itype, cfg):
        raise CopyKept(KEPT_BLOCKED)
    secret = decrypt_value(integration.credentials) if integration.credentials else None
    return cfg, bound_credentials(itype, integration.id, json.loads(secret) if secret else {})


def _prepare(db: Session, row: TrashedCopy, record: FileRecord) -> _Job | None:
    """Collect all that is needed to reach the copy, so that no connection is held meanwhile."""
    integration = db.get(UserIntegration, row.integration_id)
    if integration is None or integration.owner_id != record.owner_id or integration.integration_type not in PLACES:
        return None
    copy = describe_copy(db, record, int(integration.id))
    if copy is None:
        return None
    if row.wanted == GONE and _is_shared(db, record, integration, copy.name, copy.link):
        raise CopyKept(KEPT_SHARED)
    cfg, creds = reach(integration, record)
    db.expunge(record)
    return _Job(PLACES[str(integration.integration_type)](cfg, creds), copy, record, int(integration.id))


def _remember(row_id: int, undo: dict[str, Any]) -> None:
    with SessionLocal() as db:
        db.query(TrashedCopy).filter(TrashedCopy.id == row_id).update({"undo": json.dumps(undo)})
        db.commit()


def _take(job: _Job, row_id: int, undo: str | None) -> str:
    item = job.place.look(job.copy)
    if item is None:
        # After an interruption the copy may be gone already; then it can still be brought back.
        state = REMOVED if undo else MISSING
    else:
        _remember(row_id, item)  # first, so that an interruption never leaves a deleted copy without a way back
        _remember(row_id, job.place.take(item))
        state = REMOVED
    if job.copy.companion:
        try:
            job.place.drop_companion(job.copy)
            from app.tasks.agent_sidecar import rewrite_month_index

            rewrite_month_index(job.record, job.integration_id)
        except Exception as exc:  # noqa: BLE001 - the document itself is gone
            logger.warning("Companion file of %s stays: %s", job.record.id, type(exc).__name__)
    return state


def _bring_back(job: _Job, undo: dict[str, Any]) -> None:
    from app.tasks.agent_sidecar import queue_sidecar_refresh
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    try:
        restored = job.place.put(undo)
    except Exception as exc:  # noqa: BLE001 - for example when the storage has emptied its trash
        logger.info("Copy of file %s cannot be restored (%s), filing it again", job.record.id, type(exc).__name__)
        restored = False
    if restored:
        if job.copy.companion:
            queue_sidecar_refresh(int(job.record.id))
    else:
        # A problem from here on shows in the lists of letters that could not be filed.
        upload_to_user_integration.delay(str(job.copy.local), job.integration_id, int(job.record.id))


def _claim(row_id: int) -> bool:
    now = _now()
    with SessionLocal() as db:
        taken = (
            db.query(TrashedCopy)
            .filter(
                TrashedCopy.id == row_id,
                or_(
                    TrashedCopy.state == OPEN,
                    (TrashedCopy.state == WORKING) & (TrashedCopy.updated_at < now - STALE_AFTER),
                ),
            )
            .update({"state": WORKING, "updated_at": now}, synchronize_session=False)
        )
        db.commit()
    return bool(taken)


def _finish(row_id: int, wanted: str, state: str, reason: str | None = None) -> bool:
    """Store the result. ``False`` when the person changed their mind meanwhile, then the row is open again."""
    values: dict[str, Any] = {"state": state, "reason": reason, "updated_at": _now()}
    if state == RETURNED:
        values["undo"] = None
    with SessionLocal() as db:
        row = db.query(TrashedCopy).filter(TrashedCopy.id == row_id)
        same = row.filter(TrashedCopy.wanted == wanted).update(values, synchronize_session=False)
        if not same:
            row.update({"state": OPEN, "updated_at": _now()}, synchronize_session=False)
        db.commit()
    return bool(same)


def _settle_row(row_id: int, last_try: bool) -> str:
    """Do what is wanted for one copy and return the state it is in now."""
    while _claim(row_id):
        with SessionLocal() as db:
            row = db.get(TrashedCopy, row_id)
            record = with_trashed(db.query(FileRecord)).filter(FileRecord.id == row.file_id).first() if row else None
            if row is None or record is None:
                return MISSING
            wanted, undo = str(row.wanted), row.undo
            state, reason, job = FAILED, None, None
            try:
                job = _prepare(db, row, record)
            except CopyKept as kept:
                state, reason = KEPT, kept.reason
        try:
            if wanted == BACK:
                if undo and state == KEPT:  # the address is not allowed any more, so the copy cannot come back
                    state, reason = FAILED, None
                else:
                    if undo and job is not None:
                        _bring_back(job, json.loads(undo))
                    state = RETURNED
            elif job is not None:
                state = _take(job, row_id, undo)
        except CopyKept as kept:
            state, reason = KEPT, kept.reason
        except Exception as exc:  # noqa: BLE001 - tried again by the task
            logger.warning("Copy %s (%s) not settled: %s", row_id, wanted, type(exc).__name__)
            state = FAILED if last_try else OPEN
        if _finish(row_id, wanted, state, reason):
            return state
    return WORKING


def settle(file_id: int, *, last_try: bool = False) -> dict[int, str]:
    """Carry out what is open for the copies of one document. Safe to repeat.

    Returns:
        The state of every copy that was worked on, by row. ``open`` means: try again later.
    """
    with SessionLocal() as db:
        ids = [
            int(row_id)
            for (row_id,) in db.query(TrashedCopy.id)
            .filter(TrashedCopy.file_id == file_id, TrashedCopy.state.in_((OPEN, WORKING)))
            .order_by(TrashedCopy.id)
        ]
    return {row_id: _settle_row(row_id, last_try) for row_id in ids}
