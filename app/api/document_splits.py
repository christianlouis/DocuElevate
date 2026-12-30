"""Split proposals for multi-letter scans (#1355).

The dry run, the per-file check, a verdict, a changed division and a
recalculation write to ``document_split_proposals`` and nowhere else. Only
``POST /document-splits/{file_id}/apply`` and the answer "Split is right" to the
question about a scan (:mod:`app.utils.split_start`) create documents: a person
asks for it, and the scan itself stays as it is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess  # noqa: S404 - fixed argument list, no shell
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import require_admin, require_login
from app.config import settings
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, DocumentSplitProposal, FileRecord, TribeMembership
from app.tasks.document_split import (
    DEFAULT_BATCH_SIZE,
    MAX_BATCH_SIZE,
    analyse_file,
    queue_split_batch,
    recalculate_split_proposal,
    source_pdf_path,
    store_proposal,
)
from app.utils.agent_access import require_content
from app.utils.audit_service import record_event_from_request
from app.utils.document_boundaries import DETECTOR_VERSION, extract_page_texts
from app.utils.file_status import get_files_processing_status
from app.utils.i18n import translate
from app.utils.page_turns import PageTurnError, count_pages
from app.utils.pass_on import address_to, addressees, deliver_to, take_back, takers
from app.utils.signed_pdf import signed_file
from app.utils.split_edit import (
    DECIDED_BY_PERSON,
    LOCKED_STATUSES,
    SPLIT_STATUSES,
    InvalidParts,
    droppable_pages,
    dropped_pages,
    is_protected,
    load_data,
    new_division,
    ranges_of,
    recalc_pending,
    set_person_parts,
    start_again,
    start_by_hand,
    store_new_division,
    take_new_division,
)
from app.utils.split_start import queue_split, start_split
from app.utils.stack_letters import stack_letters
from app.utils.stack_people import people_by_page
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, has_file_role

logger = logging.getLogger(__name__)

router = APIRouter()

DbSession = Annotated[Session, Depends(get_db)]


class SplitDryRunRequest(BaseModel):
    """Options for the corpus dry run."""

    after_id: int = Field(0, ge=0, description="Resume after this file id")
    batch_size: int = Field(DEFAULT_BATCH_SIZE, ge=1, le=MAX_BATCH_SIZE)
    owner_id: str | None = Field(None, description="Only analyse this owner's files")
    force: bool = Field(False, description="Recompute proposals already stored for this detector version")


def _serialise(row: DocumentSplitProposal, record: FileRecord | None = None) -> dict:
    proposal = None
    if row.parts:
        try:
            proposal = json.loads(row.parts)
            if isinstance(proposal, dict):
                # The worker outbox contains internal paths and recipient sheet IDs.
                proposal.pop("ingest", None)
                proposal.pop("earlier", None)
                proposal.pop("again", None)
                proposal.pop("separator_codes", None)
                proposal.pop("recalc", None)
        except (TypeError, ValueError):
            proposal = None
    data = {
        "file_id": row.file_id,
        "status": row.status,
        "page_count": row.page_count,
        "part_count": row.part_count,
        "confidence": row.confidence,
        "detector_version": row.detector_version,
        "detail": row.detail,
        "proposal": proposal,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if record is not None:
        data["filename"] = record.original_filename
    return data


@router.post("/admin/document-splits/dry-run", status_code=status.HTTP_202_ACCEPTED)
def start_split_dry_run(body: SplitDryRunRequest, _admin: Annotated[dict, Depends(require_admin)]) -> dict:
    """Queue the split dry run over stored PDFs. It changes no document."""
    task = queue_split_batch(
        after_id=body.after_id,
        batch_size=body.batch_size,
        owner_id=body.owner_id,
        force=body.force,
        chain=True,
    )
    logger.info("Split dry run queued: after_id=%s batch_size=%s", body.after_id, body.batch_size)
    return {"status": "queued", "task_id": task.id, "detector_version": DETECTOR_VERSION}


@router.get("/admin/document-splits/report")
def split_report(
    request: Request,
    db: DbSession,
    _admin: Annotated[dict, Depends(require_admin)],
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """Summarise the dry run: counts per status and the files that would be split.

    Counts cover every analysed file. The file list goes through the owner
    filter, so other users' private documents are counted but not listed.
    """
    counts = {
        s: n
        for s, n in db.query(DocumentSplitProposal.status, func.count(DocumentSplitProposal.id))
        .group_by(DocumentSplitProposal.status)
        .all()
    }
    parts_total = (
        db.query(func.coalesce(func.sum(DocumentSplitProposal.part_count), 0))
        .filter(DocumentSplitProposal.status.in_(["proposed", "needs_review"]))
        .scalar()
    )
    last_file_id = db.query(func.max(DocumentSplitProposal.file_id)).scalar()

    query = db.query(DocumentSplitProposal, FileRecord).join(FileRecord, FileRecord.id == DocumentSplitProposal.file_id)
    query = apply_owner_filter(query, request)
    if status_filter:
        query = query.filter(DocumentSplitProposal.status == status_filter)
    else:
        query = query.filter(DocumentSplitProposal.status.in_(["proposed", "needs_review"]))
    total = query.count()
    rows = query.order_by(DocumentSplitProposal.file_id).offset(offset).limit(limit).all()
    return {
        "detector_version": DETECTOR_VERSION,
        "counts": counts,
        "files_to_split": counts.get("proposed", 0) + counts.get("needs_review", 0),
        "parts_total": int(parts_total or 0),
        "last_file_id": last_file_id,
        "total": total,
        "items": [_serialise(row, record) for row, record in rows],
    }


@router.get("/files/{file_id}/split-proposal")
@require_login
def get_split_proposal(request: Request, file_id: int, db: DbSession):
    """Return the stored split proposal for a file the user can see."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    require_content(request, record)
    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No split proposal yet")
    return _serialise(row, record)


@router.post("/files/{file_id}/split-proposal")
@require_login
async def analyse_split_proposal(request: Request, file_id: int, db: DbSession):
    """Analyse one file now and store its split proposal. The file is not changed."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id).first()
    if row is not None and is_protected(row):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This proposal was already decided or changed by a person"
        )
    values = await run_in_threadpool(analyse_file, record)
    row = store_proposal(db, record.id, values)
    db.commit()
    db.refresh(row)
    return _serialise(row, record)


# ---------------------------------------------------------------------------
# Review page for owners and Tribe admins (/files/splits)
# ---------------------------------------------------------------------------

OPEN_STATUSES = ("proposed", "needs_review")
REVIEW_CHOICES = ("correct", "wrong", "later")
THUMBNAIL_TIMEOUT_SECONDS = 20


class SplitReviewRequest(BaseModel):
    """A person's verdict on one split proposal; ``None`` clears it."""

    review: Literal["correct", "wrong", "later"] | None = None
    people: list[str] = Field(
        default_factory=list, max_length=50, description="With ``wrong``: whom the scan, kept as one letter, is for"
    )


class KeepWholeRequest(BaseModel):
    """Whether the whole scan stays a document of its own next to its letters."""

    keep: bool


class SplitPart(BaseModel):
    """One document inside a scan: first and last page, counted from 1."""

    start: int = Field(ge=1)
    end: int = Field(ge=1)
    people: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Whom the letter is addressed to; it stays with the owner of the scan only when they are named or nobody is",
    )


class SplitPartsRequest(BaseModel):
    """The division a person chose, in page order."""

    parts: list[SplitPart] = Field(min_length=1, max_length=2000)
    dropped: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list,
        max_length=2000,
        description="Pages the person throws away, for example blank backs. They go into no letter; the scan keeps them",
    )

    def ranges(self) -> list[tuple[int, int]]:
        """Return the parts as 0-based inclusive page ranges."""
        return [(part.start - 1, part.end - 1) for part in self.parts]


class SplitRecalculateRequest(BaseModel):
    """What was wrong with the division on record; ``None`` just asks again."""

    hint: Literal["fewer", "more"] | None = None


def _admin_tribes(db: Session, user_id: str | None) -> set[tuple[str, str]]:
    """Return the ``(tenant_id, tribe_id)`` pairs in which *user_id* is a Tribe admin."""
    if not user_id:
        return set()
    rows = (
        db.query(TribeMembership.tenant_id, TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == user_id, TribeMembership.role == "admin")
        .all()
    )
    return {(tenant, tribe) for tenant, tribe in rows}


def _can_review(db: Session, record: FileRecord, user_id: str | None, admin_tribes: set[tuple[str, str]]) -> bool:
    """Owners and editors of the file may judge its proposal, and so may the admin of its Tribe.

    A Tribe admin never sees or judges another member's private document.
    """
    if has_file_role(record, user_id, db, FILE_SHARE_ROLE_EDITOR):
        return True
    key = (cast(str, record.tenant_id), cast(str, record.tribe_id))
    return not record.is_private and key in admin_tribes


def _children(db: Session, request: Request, file_ids: list[int]) -> dict[int, list[dict]]:
    """Return the documents made from each scan in *file_ids*, as far as the user may see them."""
    if not file_ids:
        return {}
    query = db.query(FileRecord).filter(FileRecord.split_parent_id.in_(file_ids))
    children: dict[int, list[dict]] = {}
    for child in apply_owner_filter(query, request).order_by(FileRecord.id).all():
        entry = {"id": child.id, "filename": child.original_filename}
        children.setdefault(cast(int, child.split_parent_id), []).append(entry)
    return children


def _review_item(
    row: DocumentSplitProposal | SimpleNamespace,
    record: FileRecord,
    can_review: bool,
    can_apply: bool,
    children: list[dict] | None = None,
) -> dict:
    data = load_data(row)
    page_count = int(row.page_count or 0)
    recalc = data.get("recalc") or {}
    return {
        "file_id": row.file_id,
        "filename": record.original_filename,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "status": row.status,
        "page_count": row.page_count,
        "part_count": row.part_count,
        "confidence": row.confidence,
        "parts": [{"start": first + 1, "end": last + 1} for first, last in ranges_of(data)],
        "dropped": [page + 1 for page in sorted(dropped_pages(data))],
        "droppable": [page + 1 for page in sorted(droppable_pages(data, page_count))],
        "edited": data.get("decided_by") == DECIDED_BY_PERSON,
        "recalculating": recalc_pending(data),
        "recalc_outcome": recalc.get("outcome"),
        "apply_failed": bool(data.get("apply_failed")),
        "review": row.review,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "can_review": can_review,
        "can_apply": can_apply,
        "keep_whole": bool(row.keep_whole),
        "can_keep_whole": can_apply and not record.tribe_intake,
        "children": children or [],
    }


def _can_apply(db: Session, record: FileRecord, user_id: str | None) -> bool:
    """Splitting creates documents in the owner's account, so only owners and editors may do it.

    A Tribe admin may correct a proposal, but not file documents for another member.
    """
    return has_file_role(record, user_id, db, FILE_SHARE_ROLE_EDITOR)


def _reviewable(
    db: Session, request: Request, file_id: int, *, lock: bool = False
) -> tuple[DocumentSplitProposal, FileRecord, str | None]:
    """Return proposal, file and user id, or raise 404/403 when the user may not work on the proposal."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    query = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id)
    row = (query.with_for_update() if lock else query).first() if record is not None else None
    if record is None or row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No split proposal for this file")
    user_id = get_current_owner_id(request)
    if not _can_review(db, record, user_id, _admin_tribes(db, user_id)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to review this proposal")
    return row, record, user_id


def _require_editable(row: DocumentSplitProposal) -> None:
    if row.status in LOCKED_STATUSES:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This scan is already being split")
    if recalc_pending(load_data(row)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This proposal is being recalculated")
    if row.status not in (*OPEN_STATUSES, "single"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This scan has no pages to divide")


def _set_parts(row: DocumentSplitProposal | SimpleNamespace, body: SplitPartsRequest) -> None:
    try:
        set_person_parts(row, body.ranges(), {page - 1 for page in body.dropped})
    except InvalidParts as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"The parts do not fit the scan: {exc}"
        ) from exc


def _check_people(db: Session, record: FileRecord, user_id: str | None, chosen: list[str]) -> None:
    """Refuse people the letters of this scan cannot go to, and anybody but the owner who chooses some."""
    if not chosen:
        return
    if not has_file_role(record, user_id, db, "owner"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can say whom a letter is for")
    allowed = {record.owner_id, *(person.user_id for person in takers(db, record, tribe_people(db, user_id)))}
    if record.tribe_intake or not allowed.issuperset(chosen):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Somebody on the list is not in your Tribe"
        )


def _audit_people(db: Session, request: Request, file_id: int, people: list[list[str]]) -> None:
    if any(people):
        record_event_from_request(
            db,
            request,
            action="letters_addressed",
            resource_type="file",
            resource_id=str(file_id),
            details={"people": people},
        )


@router.get("/document-splits")
@require_login
def list_split_proposals(
    request: Request,
    db: DbSession,
    review: Annotated[Literal["open", "correct", "wrong", "later", "split", "all"], Query()] = "open",
    status_filter: Annotated[Literal["proposed", "needs_review", "all"], Query(alias="status")] = "all",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """List split proposals for the documents the user can see, newest first.

    Goes through the owner filter, so a user sees proposals for their own documents and
    the shared (not private) documents of their Tribes. ``can_review`` says whether the
    user may judge a proposal: owners, editors and Tribe admins may.
    """
    visible = apply_owner_filter(
        db.query(DocumentSplitProposal, FileRecord).join(FileRecord, FileRecord.id == DocumentSplitProposal.file_id),
        request,
    )
    base = visible.filter(DocumentSplitProposal.status.in_(OPEN_STATUSES))
    split = visible.filter(DocumentSplitProposal.status.in_(SPLIT_STATUSES))

    counts: dict[str, int] = {"open": 0, "correct": 0, "wrong": 0, "later": 0, "split": split.count()}
    for verdict, n in (
        base.with_entities(DocumentSplitProposal.review, func.count(DocumentSplitProposal.id))
        .group_by(DocumentSplitProposal.review)
        .all()
    ):
        counts["open" if verdict is None else verdict] = counts.get(verdict or "open", 0) + n

    query = split if review == "split" else base
    if status_filter != "all" and review != "split":
        query = query.filter(DocumentSplitProposal.status == status_filter)
    if review == "open":
        query = query.filter(DocumentSplitProposal.review.is_(None))
    elif review not in ("all", "split"):
        query = query.filter(DocumentSplitProposal.review == review)
    total = query.count()
    rows = query.order_by(DocumentSplitProposal.file_id.desc()).offset(offset).limit(limit).all()
    user_id = get_current_owner_id(request)
    admin_tribes = _admin_tribes(db, user_id)
    children = _children(db, request, [row.file_id for row, _ in rows if row.status in SPLIT_STATUSES])
    return {
        "counts": counts,
        "total": total,
        "items": [
            _review_item(
                row,
                record,
                _can_review(db, record, user_id, admin_tribes),
                _can_apply(db, record, user_id),
                children.get(row.file_id),
            )
            for row, record in rows
        ],
    }


@router.post("/document-splits/{file_id}/review")
@require_login
def review_split_proposal(request: Request, file_id: int, body: SplitReviewRequest, db: DbSession) -> dict:
    """Store a verdict on one proposal. It changes neither the file nor the proposal itself."""
    row, record, user_id = _reviewable(db, request, file_id)
    if row.status in SPLIT_STATUSES:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This scan is already split")
    chosen = body.people if body.review == "wrong" else []
    _check_people(db, record, user_id, chosen)
    added = address_to(db, record, chosen)
    if body.review is None and has_file_role(record, user_id, db, "owner"):
        for person_id in addressees(db, file_id):  # the verdict is taken back, so the letter comes back too
            take_back(db, file_id, person_id)
    row.review = body.review
    row.reviewed_by = user_id if body.review else None
    row.reviewed_at = datetime.now(timezone.utc) if body.review else None
    if body.review:
        from app.utils.attention_items import KIND_SPLIT, close_for_file

        close_for_file(db, KIND_SPLIT, file_id, actor=user_id, channel="web")
    db.commit()
    _audit_people(db, request, file_id, [added])
    deliver_to(record, added)
    logger.info("Split proposal reviewed: file_id=%s review=%s", file_id, body.review)
    return _review_item(row, record, True, _can_apply(db, record, user_id))


@router.get("/document-splits/{file_id}")
@require_login
def get_review_item(request: Request, file_id: int, db: DbSession) -> dict:
    """Return one proposal as the review page shows it, for example while it is being recalculated."""
    row, record, user_id = _reviewable(db, request, file_id)
    children = _children(db, request, [file_id]) if row.status in SPLIT_STATUSES else {}
    can_apply = _can_apply(db, record, user_id)
    division = new_division(row) if can_apply else None
    if division is not None and load_data(division).get("apply_failed"):
        return _review_item(division, record, True, can_apply)  # who waits for the new letters learns that it failed
    return _review_item(row, record, True, can_apply, children.get(file_id))


@router.get("/document-splits/{file_id}/people")
@require_login
def get_scan_people(request: Request, file_id: int, db: DbSession) -> dict:
    """Say whom the pages of a scan name, so that the split page can suggest a person for every letter.

    ``people`` are the owner of the scan (first) and everyone the owner may address a letter to. ``pages`` holds one
    list per page with places in ``people``; it is empty for a page that names nobody. Only the owner of a scan from a
    personal source gets an answer: letters of a shared intake are assigned in the Tribe inbox. No AI, nothing changes.
    """
    _row, record, user_id = _reviewable(db, request, file_id)
    empty: dict = {"people": [], "pages": []}
    if record.tribe_intake or not record.owner_id or not has_file_role(record, user_id, db, "owner"):
        return empty
    require_content(request, record)
    everyone = tribe_people(db, user_id)
    others = takers(db, record, everyone)
    if not others:
        return empty
    people = [*(person for person in everyone if person.user_id == record.owner_id), *others]
    path = source_pdf_path(record)
    db.close()  # give the connection back before the slow part
    try:
        texts = extract_page_texts(path) if path else []
    except Exception as exc:  # noqa: BLE001 - without a suggestion the person can still choose
        logger.info("Could not read whom the pages of file_id=%s are for: %s", file_id, type(exc).__name__)
        texts = []
    again = db.get(FileRecord, file_id)
    places = {person.user_id: place for place, person in enumerate(people)}
    pages = people_by_page(db, again, texts, people) if again is not None else []
    return {
        "people": [{"id": person.user_id, "name": person.name, "color": person.color} for person in people],
        "pages": [[places[user] for user in page if user in places] for page in pages],
    }


@router.get("/document-splits/{file_id}/letters")
@require_login
def get_split_letters(request: Request, file_id: int, db: DbSession) -> dict:
    """Return the letters one split scan became: title, people, missing pages.

    ``title`` stays empty until a letter has been read, so poll until every letter has one. Only letters the user
    may see are returned, and only names of people in the user's own Tribes.
    """
    row, _record, user_id = _reviewable(db, request, file_id)
    return {"status": row.status, "letters": stack_letters(db, request, row, tribe_people(db, user_id))}


def _cannot_start(request: Request, key: str) -> HTTPException:
    from app.api.files import _metadata_locale

    return HTTPException(status.HTTP_409_CONFLICT, translate(key, _metadata_locale(request)))


@router.post("/document-splits/{file_id}/start")
@require_login
def start_split_by_hand(
    request: Request,
    file_id: int,
    db: DbSession,
    again: Annotated[bool, Query(description="Begin a new division of a scan that is split already")] = False,
) -> dict:
    """Let a person cut any PDF with several pages, also one that no check took for a stack.

    Only prepares the proposal that the split page (``path``) shows. Nothing is split, and no AI is asked. With
    ``again`` a split scan gets a second division: until it is applied, nothing changes, and the letters there are stay.
    """
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    require_content(request, record)
    if not _can_apply(db, record, get_current_owner_id(request)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner or an editor can split this document"
        )
    proposals = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == file_id)
    row = proposals.first()
    again = again and row is not None and row.status == "applied"
    if again or row is None or row.status not in SPLIT_STATUSES:  # a split one just shows its letters
        processing = get_files_processing_status(db, [file_id])[file_id]["status"] == "processing"
        if processing or (not again and row is not None and row.status in LOCKED_STATUSES):
            raise _cannot_start(request, "turn_pages.error_busy")
        path = source_pdf_path(record)
        if path is None:
            raise _cannot_start(request, "split_document.error_no_file")
        if signed_file(record):
            raise _cannot_start(request, "split_document.error_signed")
        db.rollback()  # nothing is held while the PDF is read
        try:
            pages = count_pages(path)
        except PageTurnError as error:
            raise _cannot_start(request, f"turn_pages.error_{error.reason}") from None
        if pages < 2:
            raise _cannot_start(request, "split_document.error_one_page")
        row = proposals.with_for_update().first()
        if again:
            if row is None or row.status != "applied":
                raise _cannot_start(request, "turn_pages.error_busy")
            if pages != row.page_count:  # the pages on the screen would not be those of the division
                raise _cannot_start(request, "split_document.error_no_file")
            start_again(row)
            db.commit()
            return {"file_id": file_id, "path": f"/files/splits?scan={file_id}&cut=1"}
        if row is None:
            # Version 0: the automatic check has not seen this document yet and may still do so.
            row = DocumentSplitProposal(file_id=file_id, status="single", detector_version=0)
            db.add(row)
        start_by_hand(row, pages)
        try:
            db.commit()
        except IntegrityError:  # a second click was faster and has prepared the same
            db.rollback()
    return {"file_id": file_id, "path": f"/files/splits?scan={file_id}&cut=1"}


@router.put("/document-splits/{file_id}/parts")
@require_login
def set_split_parts(request: Request, file_id: int, body: SplitPartsRequest, db: DbSession) -> dict:
    """Store the division a person chose by cutting and joining. The scan is not split yet.

    Every page must be in a part, except pages the check itself left out (blank pages, separator sheets) and pages the
    person throws away (``dropped``). Those may also lie inside a part.
    """
    row, record, user_id = _reviewable(db, request, file_id, lock=True)
    division = new_division(row) if _can_apply(db, record, user_id) else None
    if division is not None:
        _set_parts(division, body)
        store_new_division(row, division)
        db.commit()
        return _review_item(division, record, True, True)
    _require_editable(row)
    _set_parts(row, body)
    db.commit()
    return _review_item(row, record, True, _can_apply(db, record, user_id))


@router.post("/document-splits/{file_id}/recalculate", status_code=status.HTTP_202_ACCEPTED)
@require_login
def recalculate_split(request: Request, file_id: int, body: SplitRecalculateRequest, db: DbSession) -> dict:
    """Ask for a new division of one scan. The answer replaces the proposal; the file is not changed.

    Runs in a worker. Poll ``GET /document-splits/{file_id}`` until ``recalculating`` is false.
    """
    row, record, user_id = _reviewable(db, request, file_id, lock=True)
    _require_editable(row)
    data = load_data(row)
    token = uuid.uuid4().hex
    before = row.parts
    data["recalc"] = {"token": token, "hint": body.hint, "requested_at": datetime.now(timezone.utc).isoformat()}
    row.parts = json.dumps(data)
    db.commit()
    try:
        recalculate_split_proposal.delay(file_id, token)
    except Exception as exc:
        logger.warning("Could not queue split recalculation for file_id=%s: %s", file_id, type(exc).__name__)
        row.parts = before
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Could not start the recalculation"
        ) from exc
    logger.info("Split recalculation queued: file_id=%s hint=%s", file_id, body.hint)
    return _review_item(row, record, True, _can_apply(db, record, user_id))


@router.post("/document-splits/{file_id}/apply", status_code=status.HTTP_202_ACCEPTED)
@require_login
def apply_split(request: Request, file_id: int, body: SplitPartsRequest, db: DbSession) -> dict:
    """Split one scan into the given parts now.

    Each part becomes a new document of the scan's owner and goes through the normal processing and
    delivery. With ``people`` the letter lies with them and is delivered to their storage; the owner can
    still open it. The scan stays as it is. A second call for the same scan is refused, unless a new division was begun
    (``/start?again=true``). Then letters whose pages did not change stay the same documents, and all others stay as well.
    """
    from app.utils.attention_items import KIND_SPLIT, close_for_file

    row, record, user_id = _reviewable(db, request, file_id, lock=True)
    if not _can_apply(db, record, user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner or an editor can split this scan"
        )
    again = new_division(row) is not None
    if not again:
        _require_editable(row)
    if signed_file(record):
        raise _cannot_start(request, "split_document.error_signed")
    if len(body.parts) < 2:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="A split needs two or more parts")
    people = [part.people for part in body.parts]
    _check_people(db, record, user_id, [person for part in people for person in part])
    if again:
        take_new_division(row)
    _set_parts(row, body)
    ingest = start_split(db, row, record, user_id, people=people)
    if ingest is None:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This scan is already being split")
    close_for_file(db, KIND_SPLIT, file_id, actor=user_id, channel="web")
    db.commit()
    db.refresh(row)
    queue_split(file_id, ingest)
    _audit_people(db, request, file_id, people)
    logger.info("Split by hand queued: file_id=%s parts=%s", file_id, len(body.parts))
    return _review_item(row, record, True, True)


@router.post("/document-splits/{file_id}/keep-whole")
@require_login
def keep_whole_scan(request: Request, file_id: int, body: KeepWholeRequest, db: DbSession) -> dict:
    """Keep the whole scan as a document next to its letters, or only the letters. Possible before and after the split.

    Nothing is deleted when it is switched off: the scan just no longer appears among the letters. A scan that was
    split right on intake was never read as a whole; it is then processed and delivered like a new upload.
    """
    from app.tasks.split_on_ingest import never_read, read_whole_scan

    row, record, user_id = _reviewable(db, request, file_id, lock=True)
    if not _can_apply(db, record, user_id) or record.tribe_intake:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner or an editor can keep the whole scan"
        )
    if row.status not in (*OPEN_STATUSES, *SPLIT_STATUSES, "single"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This scan is still being checked")
    read = body.keep and not row.keep_whole and row.status == "applied" and never_read(db, record)
    row.keep_whole = body.keep
    db.commit()
    if read:
        try:
            queued = read_whole_scan(record)
        except Exception as exc:  # noqa: BLE001 - the broker is away: take the choice back, so it can be made again
            logger.warning("Could not queue the whole scan of file_id=%s: %s", file_id, type(exc).__name__)
            queued = False
        if not queued:
            row.keep_whole = False
            db.commit()
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Could not read the scan")
    logger.info("Whole scan kept: file_id=%s keep=%s", file_id, body.keep)
    children = _children(db, request, [file_id]) if row.status in SPLIT_STATUSES else {}
    return _review_item(row, record, True, True, children.get(file_id))


# Page thumbnails: at most this many pdftoppm runs per process at once. Every authenticated
# request also holds a database connection for its lifecycle lock, so a page full of
# thumbnails must stay cheap: rendered images are cached on disk and the request's own
# database session is released before rendering.
THUMBNAIL_MAX_PARALLEL = 2
_thumbnail_slots = threading.BoundedSemaphore(THUMBNAIL_MAX_PARALLEL)


def _thumbnail_cache_path(file_id: int, pdf_path: str, page: int, width: int) -> str | None:
    """Return the cache file for one rendered page, keyed by the source file's identity."""
    try:
        stat = os.stat(pdf_path)
    except OSError:
        return None
    key = f"{file_id}-{page}-{width}-{stat.st_size}-{int(stat.st_mtime)}"
    return os.path.join(settings.workdir, "tmp", "split-thumbs", str(file_id), key + ".png")


def _render_thumbnail(pdf_path: str, page: int, width: int) -> bytes | None:
    """Render one page of *pdf_path* as a PNG *width* pixels wide, or ``None`` when that fails."""
    with _thumbnail_slots, tempfile.TemporaryDirectory(prefix="split-thumb-") as work_dir:
        prefix = os.path.join(work_dir, "page")
        command = [
            "pdftoppm",
            "-png",
            "-singlefile",
            "-scale-to-x",
            str(width),
            "-scale-to-y",
            "-1",
            "-f",
            str(page),
            "-l",
            str(page),
            pdf_path,
            prefix,
        ]
        try:
            subprocess.run(  # noqa: S603
                command, check=False, capture_output=True, timeout=THUMBNAIL_TIMEOUT_SECONDS
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.info("Page thumbnail failed: %s", type(exc).__name__)
            return None
        image = prefix + ".png"
        if not os.path.exists(image):
            return None
        with open(image, "rb") as fh:
            return fh.read()


def _cached_thumbnail(file_id: int, pdf_path: str, page: int, width: int) -> bytes | None:
    """Return the page image from the disk cache, rendering and storing it on a miss."""
    cache_path = _thumbnail_cache_path(file_id, pdf_path, page, width)
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, "rb") as fh:
                return fh.read()
        except OSError:
            pass
    image = _render_thumbnail(pdf_path, page, width)
    if image is not None and cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), mode=0o700, exist_ok=True)
            tmp_path = cache_path + ".part"
            with open(tmp_path, "wb") as fh:
                fh.write(image)
            os.replace(tmp_path, cache_path)
        except OSError:
            logger.info("Could not cache page thumbnail for file_id=%s", file_id)
    return image


@router.get("/files/{file_id}/pages/{page}/thumbnail")
@require_login
async def page_thumbnail(
    request: Request,
    file_id: int,
    page: int,
    db: DbSession,
    width: Annotated[int, Query(ge=60, le=2400)] = 200,
) -> Response:
    """Return page *page* (1-based) of the PDF the split check read, as a small PNG."""
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    require_content(request, record)
    if page < 1:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    path = source_pdf_path(record)
    # Give the connection back before the slow part, so many thumbnails do not pin the pool.
    db.close()
    if not path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="PDF not found")
    # Turning a page (app.api.page_turns) changes its picture under the same address, so a browser asks again after a
    # minute and gets a short answer while nothing changed.
    headers = {"Cache-Control": "private, max-age=60"}
    if cache_path := _thumbnail_cache_path(file_id, path, page, width):
        headers["ETag"] = f'"{hashlib.sha256(f"{path}|{cache_path}".encode()).hexdigest()[:32]}"'
        if request.headers.get("if-none-match") == headers["ETag"]:
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    image = await run_in_threadpool(_cached_thumbnail, file_id, path, page, width)
    if image is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Page not found")
    return Response(content=image, media_type="image/png", headers=headers)
