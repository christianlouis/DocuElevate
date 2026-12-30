"""Copy the documents somebody already has to a storage destination they connect.

A new destination only gets the documents that arrive from then on. So DocuElevate asks once whether the existing ones
should go there too. Copying is all that happens: nothing is moved or deleted, and the other destinations stay.

Every upload is the normal :func:`app.tasks.upload_to_user_integration.upload_to_user_integration`, which checks the
rules of the destination, the recipient and the Tribe consent again. Which documents are left follows from the delivery
steps, so a run can be paused, interrupted and repeated without sending anything twice.

The queries do not use ``apply_owner_filter``: they ask which documents the filing would have sent to this destination,
not what the signed-in person may see. Documents of others come in only through :func:`_received`, which follows
:func:`app.utils.document_recipients.delivery_recipients` (a test compares the two).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import ColumnElement, and_, case, exists, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session, aliased

from app.config import settings
from app.models import (
    DocumentRecipient,
    DocumentSplitProposal,
    FileProcessingStep,
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    ProcessingLog,
    SeparatorSheet,
    StorageCopy,
    TribeMembership,
    TribeSettings,
    UserIntegration,
    UserProfile,
)
from app.utils.destination_health import DEFERRED_MARKER
from app.utils.destination_rules import (
    FILE_MISSING,
    NO_TRIBE_CONSENT,
    TRIBE_KEY,
    parse_config,
    skip_message,
    takes_tribe_mail,
)
from app.utils.i18n import format_number, translate
from app.utils.pass_on import REASON_ADDRESSEE
from app.utils.project_delivery import is_project_destination
from app.utils.protection import LEVEL_E
from app.utils.receipt_inbox import delivery_path_of
from app.utils.split_edit import SPLIT_STATUSES
from app.utils.tribe_scope import in_shared_tribe
from app.utils.user_notification import create_in_app_notification

logger = logging.getLogger(__name__)

OFFERED, RUNNING, PAUSED, STOPPED, DONE, CLOSED = "offered", "running", "paused", "stopped", "done", "closed"
EVENT_FINISHED = "storage_copy.finished"

#: Services where people keep documents. Not mail, webhooks and the search index.
STORAGE_TYPES = frozenset(
    {
        IntegrationType.DROPBOX,
        IntegrationType.GOOGLE_DRIVE,
        IntegrationType.ONEDRIVE,
        IntegrationType.SHAREPOINT,
        IntegrationType.BOX,
        IntegrationType.S3,
        IntegrationType.AZURE_STORAGE,
        IntegrationType.NEXTCLOUD,
        IntegrationType.WEBDAV,
        IntegrationType.FTP,
        IntegrationType.SFTP,
        IntegrationType.ICLOUD,
        IntegrationType.RCLONE,
        IntegrationType.PAPERLESS,
        IntegrationType.NOTION,
    }
)
#: These are saved first and signed in to afterwards.
_SIGN_IN_TYPES = frozenset(
    {IntegrationType.DROPBOX, IntegrationType.GOOGLE_DRIVE, IntegrationType.ONEDRIVE, IntegrationType.BOX}
)

#: Uploads queued per destination and minute, and how many may wait at the same time.
BATCH = 50
MAX_OPEN = 100
#: A document this new may still be on its way through the normal filing.
SETTLE = timedelta(minutes=15)
#: An upload that waits this long was lost from the queue and is queued again.
LOST_AFTER = timedelta(hours=6)
#: Stop when at least this many uploads failed and more failed than worked.
MAX_FAILURES = 5
_OPEN = ("pending", "in_progress", "queued")


class StorageCopyError(ValueError):
    """The action does not fit the state of the copy."""


def _step_name(integration_id: Any) -> str:
    return f"upload_to_user_integration_{integration_id}"


def can_copy(integration: UserIntegration) -> bool:
    """Whether existing documents can be copied to this destination at all."""
    return (
        integration.direction == IntegrationDirection.DESTINATION
        and integration.integration_type in STORAGE_TYPES
        and not is_project_destination(parse_config(integration.config))
    )


def _ready(integration: UserIntegration) -> bool:
    """Whether the destination is switched on and signed in."""
    return bool(integration.is_active) and (
        bool(integration.credentials) or integration.integration_type not in _SIGN_IN_TYPES
    )


# --- Which documents -------------------------------------------------------------------------------------------------


def _delivered(row: Any) -> ColumnElement[bool]:
    """Match recipients who get a copy, by the rules of ``delivery_recipients``. *row* is the recipient's row."""
    member = exists().where(TribeMembership.tribe_id == row.tribe_id, TribeMembership.user_id == row.user_id)
    own_sheet = exists().where(SeparatorSheet.id == row.sheet_id, SeparatorSheet.created_by == FileRecord.owner_id)
    return and_(
        row.user_id != FileRecord.owner_id,
        func.coalesce(FileRecord.protection_level, "") != LEVEL_E,
        member,
        or_(
            row.reason == "carveout",
            and_(row.reason == REASON_ADDRESSEE, func.coalesce(row.sheet_id, "") == ""),
            FileRecord.is_private.is_(False),
            and_(FileRecord.tribe_intake.is_(True), row.tribe_id == FileRecord.tribe_id),
            own_sheet,
        ),
    )


def _received(user_id: str) -> ColumnElement[bool]:
    """Match documents of others that are delivered to *user_id*."""
    row = aliased(DocumentRecipient)
    return exists().where(row.file_id == FileRecord.id, row.user_id == user_id, _delivered(row))


def _only_for_others() -> ColumnElement[bool]:
    """Match letters the Tribe files only with the people they are for (see ``owner_gets_copy``)."""
    owner_row, other, wanted = (aliased(DocumentRecipient) for _ in range(3))
    addressed = [other.file_id == FileRecord.id, other.reason == REASON_ADDRESSEE, _delivered(other)]
    switched_off = exists().where(TribeSettings.tribe_id == wanted.tribe_id, TribeSettings.file_owner_copies.is_(False))
    return and_(
        exists().where(*addressed),
        ~exists().where(
            owner_row.file_id == FileRecord.id,
            owner_row.reason == REASON_ADDRESSEE,
            owner_row.user_id == FileRecord.owner_id,
        ),
        ~exists().where(
            wanted.file_id == FileRecord.id, wanted.reason == REASON_ADDRESSEE, _delivered(wanted), ~switched_off
        ),
    )


def _own(user_id: str) -> ColumnElement[bool]:
    return and_(FileRecord.owner_id == user_id, FileRecord.tribe_intake.is_(False), ~_only_for_others())


def _through_tribe(user_id: str) -> ColumnElement[bool]:
    """Match documents that reach *user_id* only through the Tribe, like ``tribe_blocked``."""
    own_intake = and_(FileRecord.owner_id == user_id, FileRecord.tribe_intake.is_(True), ~_only_for_others())
    return or_(own_intake, _received(user_id))


def _missing_here(integration_id: int, before: datetime | None) -> ColumnElement[bool]:
    """Match documents this destination never got.

    Letters it turned away because its owner had not agreed to Tribe post count too, but only from before the run.
    """
    step = aliased(FileProcessingStep)
    name = _step_name(integration_id)
    turned_away = [
        step.file_id == FileRecord.id,
        step.step_name == name,
        step.status == "skipped",
        exists().where(
            ProcessingLog.file_id == FileRecord.id,
            ProcessingLog.step_name == name,
            ProcessingLog.status == "skipped",
            ProcessingLog.message == skip_message(NO_TRIBE_CONSENT),
        ),
    ]
    if before is not None:
        turned_away.append(step.completed_at < before)
    any_step = aliased(FileProcessingStep)
    return or_(
        ~exists().where(any_step.file_id == FileRecord.id, any_step.step_name == name),
        exists().where(*turned_away),
    )


def _to_copy(query: Query, integration: UserIntegration, *, tribe: bool, before: datetime | None = None) -> Query:
    """Limit a ``FileRecord`` query to documents that still have to go to *integration*."""
    user_id = str(integration.owner_id)
    only_its_letters = exists().where(
        DocumentSplitProposal.file_id == FileRecord.id,
        DocumentSplitProposal.status.in_(SPLIT_STATUSES),
        DocumentSplitProposal.keep_whole.is_(False),
    )
    return query.filter(
        or_(_own(user_id), _through_tribe(user_id)) if tribe else _own(user_id),
        FileRecord.deleted_at.is_(None),
        FileRecord.processed_file_path.isnot(None),
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        # Post that waits in the Tribe inbox is delivered once somebody says whom it is for.
        FileRecord.assignment_pending.is_(False),
        ~only_its_letters,
        _missing_here(int(integration.id), before),
    )


def _counts(db: Session, integration: UserIntegration) -> dict[str, int]:
    """Return number and size of the documents to copy, own ones and those through the Tribe."""
    mine = _own(str(integration.owner_id))
    size = func.coalesce(FileRecord.file_size, 0)
    row = _to_copy(
        db.query(
            func.count(FileRecord.id),
            func.coalesce(func.sum(size), 0),
            func.coalesce(func.sum(case((mine, 1), else_=0)), 0),
            func.coalesce(func.sum(case((mine, size), else_=0)), 0),
        ),
        integration,
        tribe=True,
    ).one()
    count, total, own, own_size = (int(value) for value in row)
    return {"own": own, "own_size": own_size, "tribe": count - own, "tribe_size": total - own_size}


# --- The question ----------------------------------------------------------------------------------------------------


def offer_for_new(db: Session, integration: UserIntegration) -> None:
    """Remember to ask about a destination that was just created. The caller commits."""
    if can_copy(integration):
        db.add(StorageCopy(owner_id=integration.owner_id, integration_id=integration.id, state=OFFERED))


def forget(db: Session, integration_id: int) -> None:
    """Drop the question and the run of a destination that is deleted. The caller commits."""
    db.query(StorageCopy).filter(StorageCopy.integration_id == integration_id).delete(synchronize_session=False)


def _pair(db: Session, owner_id: str, integration_id: int) -> tuple[UserIntegration, StorageCopy | None] | None:
    integration = db.query(UserIntegration).filter_by(id=integration_id, owner_id=owner_id).first()
    if integration is None or not can_copy(integration):
        return None
    return integration, db.query(StorageCopy).filter_by(integration_id=integration_id).first()


def open_questions(db: Session, owner_id: str | None) -> int:
    """Return how many destinations wait for an answer and have something to copy. One query when there are none."""
    if not owner_id:
        return 0
    rows = (
        db.query(UserIntegration)
        .join(StorageCopy, StorageCopy.integration_id == UserIntegration.id)
        .filter(StorageCopy.owner_id == owner_id, StorageCopy.state == OFFERED)
        .all()
    )
    return sum(
        1
        for row in rows
        if can_copy(row) and _ready(row) and _to_copy(db.query(FileRecord.id), row, tribe=True).first() is not None
    )


def act(db: Session, owner_id: str, integration_id: int, action: str, tribe: bool | None = None) -> StorageCopy | None:
    """Carry out what the person chose and return the row, or ``None`` when the destination is not theirs.

    Args:
        db: Database session. It is committed.
        owner_id: The signed-in person.
        integration_id: Their destination.
        action: ``offer`` (ask again), ``start``, ``pause``, ``resume`` or ``close``.
        tribe: With ``start``: whether documents from the Tribe go there, now and in future. ``None`` keeps the
            stored answer.

    Raises:
        StorageCopyError: When the action does not fit the state.
    """
    pair = _pair(db, owner_id, integration_id)
    if pair is None:
        return None
    integration, row = pair
    now = datetime.now(timezone.utc)
    if action == "offer":
        if row is None:
            row = StorageCopy(owner_id=owner_id, integration_id=integration_id, state=OFFERED)
            db.add(row)
        elif row.state in (DONE, CLOSED):
            row.state = OFFERED
    elif row is None:
        raise StorageCopyError(action)
    elif action == "start" and row.state == OFFERED and _ready(integration):
        _start(db, integration, row, tribe, now)
    elif action == "pause" and row.state == RUNNING:
        row.state = PAUSED
    elif action == "resume" and row.state in (PAUSED, STOPPED):
        row.state, row.resumed_at = RUNNING, now
    elif action == "close" and row.state != RUNNING:
        row.state = CLOSED
    else:
        raise StorageCopyError(action)
    try:
        db.commit()
    except IntegrityError:  # asked twice at the same moment
        db.rollback()
        row = db.query(StorageCopy).filter_by(integration_id=integration_id).one()
    return row


def _start(db: Session, integration: UserIntegration, row: StorageCopy, tribe: bool | None, now: datetime) -> None:
    config = parse_config(integration.config)
    if tribe is not None and takes_tribe_mail(config) != tribe:
        integration.config = json.dumps({**config, TRIBE_KEY: tribe})
        db.flush()
    wanted = takes_tribe_mail(parse_config(integration.config))
    total, newest = _to_copy(
        db.query(func.count(FileRecord.id), func.max(FileRecord.id)), integration, tribe=wanted
    ).one()
    row.state = RUNNING if total else CLOSED
    row.total, row.max_file_id = int(total or 0), int(newest or 0)
    row.started_at = row.resumed_at = now
    row.finished_at = None
    logger.info("Copy of %d existing document(s) to destination %s started", row.total, integration.id)


# --- The run ---------------------------------------------------------------------------------------------------------


def running(db: Session) -> list[int]:
    """Return the ids of all runs that go on, the one that waited longest first."""
    rows = db.query(StorageCopy.id).filter(StorageCopy.state == RUNNING).order_by(StorageCopy.updated_at)
    return [int(copy_id) for (copy_id,) in rows]


def _progress(db: Session, integration: UserIntegration, row: StorageCopy) -> dict[str, int]:
    """Return how many uploads of the run wait, are open, worked, failed or were left out."""
    step = FileProcessingStep
    since_start, since_resume = step.completed_at >= row.started_at, step.completed_at >= row.resumed_at

    def number(*conditions: Any) -> Any:
        return func.coalesce(func.sum(case((and_(*conditions), 1), else_=0)), 0)

    counted = (
        db.query(
            number(step.status.in_(_OPEN)),
            number(step.status == "success", since_start),
            number(step.status == "failure", since_start),
            number(step.status == "skipped", since_start),
            number(step.status == "success", since_resume),
            number(step.status == "failure", since_resume),
        )
        .filter(step.step_name == _step_name(integration.id), step.file_id <= row.max_file_id)
        .one()
    )
    names = ("open", "copied", "failed", "skipped", "copied_now", "failed_now")
    return dict(zip(names, (int(value) for value in counted), strict=True))


def _left(db: Session, integration: UserIntegration, row: StorageCopy) -> Query:
    wanted = takes_tribe_mail(parse_config(integration.config))
    query = _to_copy(db.query(FileRecord), integration, tribe=wanted, before=row.started_at)
    return query.filter(FileRecord.id <= row.max_file_id)


def advance(db: Session, copy_id: int, deadline: float) -> int:
    """Queue the next uploads of one run, or finish it. Returns how many were queued."""
    row = db.query(StorageCopy).filter_by(id=copy_id, state=RUNNING).first()
    integration = db.get(UserIntegration, row.integration_id) if row else None
    if row is None or integration is None or integration.paused_at is not None or not _ready(integration):
        return 0  # goes on by itself once the destination works again
    now = datetime.now(timezone.utc)
    progress = _progress(db, integration, row)
    if progress["failed_now"] >= MAX_FAILURES and progress["failed_now"] > progress["copied_now"]:
        row.state = STOPPED
        db.commit()
        logger.warning("Copy to destination %s stopped after %d failures", integration.id, progress["failed_now"])
        return 0
    left = _left(db, integration, row)
    if not progress["open"] and left.first() is None:
        _finish(db, integration, row, progress["copied"], now)
        return 0
    room = min(BATCH, MAX_OPEN - progress["open"])
    if room <= 0:
        return _queue_lost(db, integration, row, now)
    documents = left.filter(FileRecord.created_at < now - SETTLE).order_by(FileRecord.id.desc()).limit(room).all()
    queued = _queue_lost(db, integration, row, now)
    row.updated_at = now
    db.commit()
    for document in documents:
        if time.monotonic() >= deadline or not _queue(db, integration, document):
            break
        queued += 1
    return queued


def _send(path: str, integration_id: int, file_id: int) -> None:
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    upload_to_user_integration.apply_async(
        args=[path, integration_id, file_id], priority=settings.corpus_backfill_task_priority
    )


def _queue(db: Session, integration: UserIntegration, document: FileRecord) -> bool:
    """Write the delivery step and queue the upload. Returns ``False`` when the queue does not take it."""
    file_id, integration_id = int(document.id), int(integration.id)
    path = delivery_path_of(document)
    name = _step_name(integration_id)
    step = db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=name).first()
    before = (step.status, step.completed_at) if step else None
    if step is None:
        step = FileProcessingStep(file_id=file_id, step_name=name)
        db.add(step)
    now = datetime.now(timezone.utc)
    step.status, step.completed_at = ("pending", None) if path else ("skipped", now)
    if path is None:  # nothing the person could repeat, so no failure and no question about it
        db.add(ProcessingLog(file_id=file_id, step_name=name, status="skipped", message=skip_message(FILE_MISSING)))
    try:
        db.commit()
    except IntegrityError:  # the normal filing was faster
        db.rollback()
        return True
    if path is None:
        return True
    try:
        _send(path, integration_id, file_id)
    except Exception:
        logger.exception("Existing document %s could not be queued for destination %s", file_id, integration_id)
        if before is None:
            db.delete(step)
        else:
            step.status, step.completed_at = before
        db.commit()
        return False
    return True


def _queue_lost(db: Session, integration: UserIntegration, row: StorageCopy, now: datetime) -> int:
    """Queue uploads again that never started. Those waiting for a paused destination have their own way back."""
    steps = (
        db.query(FileProcessingStep)
        .filter(
            FileProcessingStep.step_name == _step_name(integration.id),
            FileProcessingStep.status == "pending",
            FileProcessingStep.file_id <= row.max_file_id,
            FileProcessingStep.updated_at < now - LOST_AFTER,
            ~func.coalesce(FileProcessingStep.error_message, "").like(f"{DEFERRED_MARKER}%"),
        )
        .limit(BATCH)
        .all()
    )
    queued = 0
    for step in steps:
        document = db.get(FileRecord, step.file_id)
        path = delivery_path_of(document) if document is not None else None
        if path is None:
            step.status, step.completed_at = "skipped", now
        else:
            _send(path, int(integration.id), int(step.file_id))
            step.updated_at = now
            queued += 1
        db.commit()
    return queued


def _finish(db: Session, integration: UserIntegration, row: StorageCopy, copied: int, now: datetime) -> None:
    row.state, row.finished_at = DONE, now
    db.commit()
    owner_id, name = str(row.owner_id), str(integration.name)
    locale = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar()
    create_in_app_notification(
        owner_id,
        EVENT_FINISHED,
        translate("storage_copy.done", locale, name=name),
        translate("storage_copy.copied", locale, done=copied, total=row.total),
    )


# --- What the page shows ---------------------------------------------------------------------------------------------


def _size(number: int, locale: str) -> str:
    """Return a size people can read, such as "3 MB" or "1.4 GB"."""
    if number >= 1000**3:
        tenths = round(number / 1000**3, 1)
        text = str(int(tenths)) if tenths == int(tenths) else f"{tenths}".replace(".", "," if locale == "de" else ".")
        return f"{text} GB"
    return f"{format_number(max(1, round(number / 1000**2)), locale)} MB"


def card(db: Session, integration: UserIntegration, row: StorageCopy, locale: str) -> dict[str, Any] | None:
    """Return what the page says about one destination, in *locale*, or ``None`` when there is nothing to say."""

    def say(key: str, **values: Any) -> str:
        shown = {k: format_number(v, locale) if isinstance(v, int) else v for k, v in values.items()}
        return translate(f"storage_copy.{key}", locale, **shown)

    name = str(integration.name)
    base: dict[str, Any] = {"integration_id": integration.id, "state": row.state, "tribe": None, "progress": None}

    def button(action: str, key: str | None = None) -> dict[str, str]:
        return {"action": action, "label": say(f"button_{key or action}")}

    if row.state == OFFERED:
        if not _ready(integration):
            return None
        counts = _counts(db, integration)
        if not counts["own"] and not counts["tribe"]:
            return None
        lines = []
        if counts["own"]:
            lines.append(say("own", count=counts["own"], size=_size(counts["own_size"], locale)))
        lines.append(say("note"))
        if counts["tribe"] or in_shared_tribe(db, str(row.owner_id)):
            key = "tribe" if counts["tribe"] else "tribe_none"
            base["tribe"] = {
                "label": say(key, count=counts["tribe"], size=_size(counts["tribe_size"], locale)),
                # Somebody whose letters all come through the Tribe would otherwise say yes to nothing.
                "checked": takes_tribe_mail(parse_config(integration.config)) or not counts["own"],
            }
        return {
            **base,
            "title": say("question", name=name),
            "lines": lines,
            "buttons": [button("start"), button("close", "no")],
        }
    if row.state == CLOSED:
        return None
    progress = _progress(db, integration, row)
    left = _left(db, integration, row).count() if row.state != DONE else 0
    finished = max(0, row.total - left - progress["open"])
    lines = [say("copied", done=progress["copied"], total=row.total)]
    if progress["skipped"]:
        lines.append(say("skipped", count=progress["skipped"]))
    if progress["failed"]:
        lines.append(say("failed", count=progress["failed"]))
    if row.state == RUNNING:
        waits = integration.paused_at is not None or not _ready(integration)
        lines.append(say("waits" if waits else "background"))
    elif row.state == STOPPED:
        lines.append(say("stopped"))
    buttons = {
        RUNNING: [button("pause")],
        PAUSED: [button("resume"), button("close", "cancel")],
        STOPPED: [button("resume"), button("close", "cancel")],
        DONE: [button("close")],
    }[row.state]
    return {
        **base,
        "title": say("done" if row.state == DONE else row.state + "_title", name=name),
        "lines": lines,
        "progress": {"done": finished if row.state != DONE else row.total, "total": row.total},
        "buttons": buttons,
    }


def cards(db: Session, owner_id: str, locale: str) -> list[dict[str, Any]]:
    """Return the questions and runs of *owner_id*, newest destination first."""
    rows = (
        db.query(UserIntegration, StorageCopy)
        .join(StorageCopy, StorageCopy.integration_id == UserIntegration.id)
        .filter(StorageCopy.owner_id == owner_id, UserIntegration.owner_id == owner_id, StorageCopy.state != CLOSED)
        .order_by(UserIntegration.id.desc())
        .all()
    )
    found = (card(db, integration, row, locale) for integration, row in rows if can_copy(integration))
    return [one for one in found if one is not None]
