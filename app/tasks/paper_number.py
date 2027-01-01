"""Hand the number on a paper original to Paperless-ngx as its archive serial number (#1949)."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import requests
from sqlalchemy.orm import Session

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileDestinationLink, FileRecord, IntegrationType, PaperOriginal, TribeMembership, UserIntegration
from app.utils.paperless_fields import NUMBER_FAILED, NUMBER_SENT, NUMBER_TAKEN, set_archive_number

logger = logging.getLogger(__name__)

_LINK_PREFIX = "user_integration_"
#: What the person most needs to know comes last.
_WEIGHT = (None, NUMBER_SENT, NUMBER_FAILED, NUMBER_TAKEN)


def _same_folders(db: Session, record: FileRecord, paper: PaperOriginal | None, user_id: str | None) -> bool:
    """Whether the number means something to *user_id*: the owner, or a member of the Tribe that counts."""
    if user_id == record.owner_id:
        return True
    return (
        paper is not None
        and db.query(TribeMembership.id).filter_by(tribe_id=paper.series, user_id=user_id).first() is not None
    )


def _try(host: str, headers: dict[str, str], document_id: int, number: int | None, previous: int | None) -> str:
    try:
        return set_archive_number(host, headers, document_id, number, previous)
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Paperless did not take the number of a paper original (%s)", type(exc).__name__)
        return NUMBER_FAILED


def _note(file_id: int, number: int, state: str) -> None:
    """Remember what became of *number*, unless the person has changed it meanwhile."""
    with SessionLocal() as db:
        paper = db.query(PaperOriginal).filter_by(file_id=file_id, number=number).one_or_none()
        if paper is not None and paper.paperless_state != state:
            # Not through the model: this is no change by the person, so the time of their last one stays.
            db.query(PaperOriginal).filter_by(file_id=file_id).update(
                {PaperOriginal.paperless_state: state, PaperOriginal.updated_at: paper.updated_at},
                synchronize_session=False,
            )
            db.commit()


def send_number_of(
    file_id: int | None, host: str, headers: dict[str, str], document_id: int, integration_id: int | None = None
) -> str | None:
    """After an upload: give the Paperless document the number of its paper, when it has one. Never raises.

    Returns:
        ``sent``, ``taken`` or ``failed``; ``None`` when there is no number to send.
    """
    if file_id is None:
        return None
    try:
        with SessionLocal() as db:
            paper = db.query(PaperOriginal).filter_by(file_id=file_id).one_or_none()
            record = db.get(FileRecord, file_id)
            if paper is None or record is None:
                return None
            if integration_id is not None:
                integration = db.get(UserIntegration, integration_id)
                if integration is None or not _same_folders(db, record, paper, integration.owner_id):
                    return None
            number, before = int(paper.number), paper.paperless_state
        state = _try(host, headers, document_id, number, None)
        _note(file_id, number, max(before, state, key=_WEIGHT.index))
        return state
    except Exception as exc:  # noqa: BLE001 - the document has arrived, the number is an extra
        logger.warning("Could not hand over the number of file %s: %s", file_id, type(exc).__name__)
        return None


def _targets(db: Session, record: FileRecord) -> list[tuple[str, dict[str, str], int]]:
    """Return every Paperless document that DocuElevate made from *record*: address, sign-in and id there."""
    from app.utils.trashed_copies import reach

    paper = db.query(PaperOriginal).filter_by(file_id=record.id).one_or_none()
    found: list[tuple[str, dict[str, str], int]] = []
    links = db.query(FileDestinationLink).filter(
        FileDestinationLink.file_id == record.id, FileDestinationLink.destination.startswith(_LINK_PREFIX)
    )
    for link in links:
        number = str(link.destination).removeprefix(_LINK_PREFIX)
        integration = db.get(UserIntegration, int(number)) if number.isdecimal() else None
        if integration is None or not integration.is_active:
            continue
        if integration.integration_type != IntegrationType.PAPERLESS:
            continue
        if not _same_folders(db, record, paper, integration.owner_id):
            continue
        try:
            cfg, creds = reach(integration, record)  # refuses addresses that are not allowed
        except Exception as exc:  # noqa: BLE001 - one broken destination must not stop the others
            logger.warning("Paperless destination %s cannot be reached: %s", integration.id, type(exc).__name__)
            continue
        host = str(cfg.get("host") or cfg.get("url") or "").rstrip("/")
        match = re.match(rf"{re.escape(host)}/documents/(\d+)(?:/|$)", str(link.url)) if host else None
        if match and creds.get("api_token"):
            found.append((host, {"Authorization": f"Token {creds['api_token']}"}, int(match.group(1))))
    return found


def _operators_target(path: str | None) -> tuple[str, dict[str, str], int] | None:
    """Return the document in the Paperless of the operator's settings. It is found by its checksum."""
    from app.tasks.upload_to_paperless import _get_headers, find_existing_document

    if not (settings.paperless_enabled and settings.paperless_host and settings.paperless_ngx_api_token):
        return None
    if not path or not os.path.isfile(path):
        return None
    host, headers = str(settings.paperless_host).rstrip("/"), _get_headers()
    document_id = find_existing_document(host, headers, path)
    return (host, headers, document_id) if document_id is not None else None


@celery.task(bind=True, max_retries=3, soft_time_limit=270, time_limit=300)
def send_paper_number(self: Any, file_id: int, previous: int | None = None) -> str | None:
    """Write the present number of a letter's paper into the copies that Paperless has already.

    *previous* is the number that was sent before; it is replaced, or taken away when the letter has no number any
    more. Running it again changes nothing.
    """
    with SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        if record is None:
            return None
        paper = db.query(PaperOriginal).filter_by(file_id=file_id).one_or_none()
        number = int(paper.number) if paper else None
        targets = _targets(db, record)
        path = str(record.processed_file_path) if record.processed_file_path else None
    own = _operators_target(path)
    if own:
        targets.append(own)
    if not targets:
        return None
    state = max((_try(*target, number, previous) for target in targets), key=_WEIGHT.index)
    if number is not None:
        _note(file_id, number, state)
    if state == NUMBER_FAILED and self.request.retries < self.max_retries:
        raise self.retry(countdown=60 * 4**self.request.retries)
    return state
