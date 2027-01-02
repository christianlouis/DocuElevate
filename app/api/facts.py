"""Document facts (#1523): due dates, deadlines, amounts and contract terms of a document."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.models import FILE_SHARE_ROLE_EDITOR, FILE_SHARE_ROLE_VIEWER, DocumentFact, FileRecord
from app.services.same_tasks import follow, may_change_twins, twins
from app.tasks.fact_backfill import queue_fact_backfill
from app.utils.agent_access import fact_for_token, require_content
from app.utils.document_facts import KINDS, STATUSES, fact_to_dict, valid_iban
from app.utils.encryption import decrypt_value, encrypt_value
from app.utils.epc_qr import EpcPayloadError, epc_payload, qr_svg_data_uri
from app.utils.fact_backfill import DEFAULT_DAYS, estimate, job_to_dict, latest_job, open_job, start_job
from app.utils.token_scopes import is_limited_token
from app.utils.upcoming import invalidate_upcoming_counts, upcoming_list
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, has_file_role

router = APIRouter(tags=["facts"])

DbSession = Annotated[Session, Depends(get_db)]


class FactBody(BaseModel):
    """Fields a person may set on a fact. Unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    kind: str | None = None
    due_date: dt.date | None = None
    amount_cents: int | None = Field(default=None, ge=0, le=10**10)
    currency: str | None = Field(default=None, pattern=r"^[A-Za-z]{3}$")
    payee: str | None = Field(default=None, max_length=200)
    iban: str | None = Field(default=None, max_length=50)
    payment_reference: str | None = Field(default=None, max_length=200)
    label: str | None = Field(default=None, min_length=1, max_length=200)
    status: str | None = None


def _file(request: Request, db: Session, file_id: int, role: str) -> FileRecord:
    query = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request)
    record = query.first()
    if record is None or not has_file_role(record, get_current_owner_id(request), db, minimum_role=role):
        raise HTTPException(status_code=404, detail="Document not found")
    return record


def _fact(request: Request, db: Session, fact_id: int) -> tuple[DocumentFact, FileRecord]:
    fact = db.get(DocumentFact, fact_id)
    if fact is None:
        raise HTTPException(status_code=404, detail="Fact not found")
    return fact, _file(request, db, fact.file_id, FILE_SHARE_ROLE_EDITOR)


def _is_owner(request: Request, record: FileRecord) -> bool:
    """True for the document's owner, who alone may see the IBAN (#1527). Single-user mode has one owner."""
    if not settings.multi_user_enabled:
        return True
    owner_id = get_current_owner_id(request)
    return owner_id is not None and record.owner_id == owner_id


def _apply(fact: DocumentFact, body: FactBody) -> None:
    data = body.model_dump(exclude_unset=True)
    if data.get("kind") is not None and data["kind"] not in KINDS:
        raise HTTPException(status_code=422, detail="Unknown kind")
    if "status" in data and data["status"] not in STATUSES:
        raise HTTPException(status_code=422, detail="Unknown status")
    if "iban" in data:
        if data["iban"]:
            clean = valid_iban(data["iban"])
            if clean is None:
                raise HTTPException(status_code=422, detail="Invalid IBAN")
            data["iban"] = encrypt_value(clean)
        else:
            data["iban"] = None
    if data.get("currency"):
        data["currency"] = data["currency"].upper()
    status = data.pop("status", None)
    for key, value in data.items():
        setattr(fact, key, value)
    if status is not None and status != fact.status:
        fact.status = status
        fact.resolved_at = dt.datetime.now(dt.timezone.utc) if status != "open" else None
    if data:
        fact.source = "user"
    if "due_date" in data or "kind" in data:
        fact.basis = None  # the person's own date, no longer the one that was counted


def _changed(request: Request, record_owner: str | None) -> None:
    """Forget the cached start page counts of everyone whose list this change touches."""
    invalidate_upcoming_counts(get_current_owner_id(request))
    if record_owner:
        invalidate_upcoming_counts(record_owner)


@router.get("/facts")
@require_login
def list_open_facts(
    request: Request,
    db: DbSession,
    status: str = "open",
    until: dt.date | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """List the caller's own facts by status, soonest first, grouped for the "what is coming up" page."""
    if status not in STATUSES:
        raise HTTPException(status_code=422, detail="Unknown status")
    page = upcoming_list(db, request, get_current_owner_id(request), status, until, limit, offset)
    if is_limited_token(request):
        ids = {item["file_id"] for item in page["items"]}
        records = {row.id: row for row in db.query(FileRecord).filter(FileRecord.id.in_(ids))}
        for item in page["items"]:  # the groups hold the same objects
            item.update(fact_for_token(request, records[item["file_id"]], item))
    return page


@router.get("/files/{file_id}/facts")
@require_login
def list_facts(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """List the facts of one document the caller may see."""
    record = _file(request, db, file_id, FILE_SHARE_ROLE_VIEWER)
    owner_view = _is_owner(request, record)
    facts = (
        db.query(DocumentFact)
        .filter(DocumentFact.file_id == file_id)
        .order_by(DocumentFact.due_date.is_(None), DocumentFact.due_date, DocumentFact.id)
        .all()
    )
    return {"facts": [fact_for_token(request, record, fact_to_dict(fact, owner_view=owner_view)) for fact in facts]}


@router.post("/files/{file_id}/facts", status_code=201)
@require_login
def create_fact(request: Request, file_id: int, body: FactBody, db: DbSession) -> dict[str, Any]:
    """Add a fact by hand."""
    record = _file(request, db, file_id, FILE_SHARE_ROLE_EDITOR)
    if body.kind not in KINDS or not body.label:
        raise HTTPException(status_code=422, detail="kind and label are required")
    if body.due_date is None and body.kind != "payment_due":
        raise HTTPException(status_code=422, detail="due_date is required for this kind")
    if body.amount_cents is not None and not body.currency:
        raise HTTPException(status_code=422, detail="currency is required with an amount")
    fact = DocumentFact(file_id=record.id, owner_id=record.owner_id, kind=body.kind, label=body.label, source="user")
    _apply(fact, body)
    fact.source = "user"
    db.add(fact)
    db.commit()
    db.refresh(fact)
    _changed(request, record.owner_id)
    return fact_to_dict(fact, owner_view=_is_owner(request, record))


@router.patch("/facts/{fact_id}")
@require_login
def update_fact(request: Request, fact_id: int, body: FactBody, db: DbSession) -> dict[str, Any]:
    """Edit a fact, or mark it done, dismissed or open again. Editing makes it the person's own fact.

    A new status also counts for the owner's other letters that name the same task.
    """
    fact, record = _fact(request, db, fact_id)
    actor, before = get_current_owner_id(request), fact.status
    others = twins(db, fact) if body.status not in (None, before) and may_change_twins(fact, actor) else []
    _apply(fact, body)
    follow(db, fact, others, actor, "web")
    if fact.status != "open":
        from app.utils.attention_items import KIND_FACT_DUE, close_for_file

        close_for_file(
            db,
            KIND_FACT_DUE,
            int(fact.file_id),
            actor=actor,
            channel="web",
            match={"fact_id": fact.id},
        )
    db.commit()
    db.refresh(fact)
    _changed(request, record.owner_id)
    return fact_to_dict(fact, owner_view=_is_owner(request, record))


@router.get("/facts/{fact_id}/payment")
@require_login
def payment_details(request: Request, fact_id: int, db: DbSession) -> dict[str, Any]:
    """Return the payment values of a ``payment_due`` fact and, when they are complete, an EPC QR code.

    Only the document's owner gets them, because they contain the decrypted IBAN. DocuElevate never initiates
    a payment: the code is read by the person's own banking app.
    """
    fact = db.get(DocumentFact, fact_id)
    if fact is None or fact.kind != "payment_due":
        raise HTTPException(status_code=404, detail="Fact not found")
    record = _file(request, db, fact.file_id, FILE_SHARE_ROLE_VIEWER)
    if not _is_owner(request, record):
        raise HTTPException(status_code=404, detail="Fact not found")
    require_content(request, record)
    iban = decrypt_value(fact.iban) if fact.iban else None
    amount = f"{fact.amount_cents / 100:.2f}" if fact.amount_cents is not None else None
    data: dict[str, Any] = {
        "fact_id": fact.id,
        "payee": fact.payee,
        "iban": iban,
        "amount": amount,
        "currency": fact.currency,
        "reference": fact.payment_reference,
        "qr": None,
        "qr_unavailable": None,
    }
    try:
        payload = epc_payload(
            name=fact.payee,
            iban=iban,
            amount_cents=fact.amount_cents,
            currency=fact.currency,
            remittance=fact.payment_reference,
        )
    except EpcPayloadError as exc:
        data["qr_unavailable"] = exc.reason
        return data
    data["qr"] = qr_svg_data_uri(payload)
    return data


@router.delete("/facts/{fact_id}", status_code=204)
@require_login
def delete_fact(request: Request, fact_id: int, db: DbSession) -> None:
    """Delete a fact the person created. Facts from extraction can only be dismissed."""
    fact, record = _fact(request, db, fact_id)
    if fact.source != "user":
        raise HTTPException(status_code=409, detail="Only facts created by hand can be deleted; dismiss it instead")
    db.delete(fact)
    db.commit()
    _changed(request, record.owner_id)


class BackfillBody(BaseModel):
    """Period of a facts backfill run: documents created on or after ``since``."""

    model_config = ConfigDict(extra="forbid")

    since: dt.date | None = None


def _since(value: dt.date | None) -> dt.date:
    return value or (dt.date.today() - dt.timedelta(days=DEFAULT_DAYS))


@router.get("/facts/backfill")
@require_login
def backfill_status(request: Request, db: DbSession, since: dt.date | None = None) -> dict[str, Any]:
    """Show how many of the caller's older documents a run would read, and the state of the latest run."""
    owner_id = get_current_owner_id(request)
    return {"estimate": estimate(db, owner_id, _since(since)), "job": job_to_dict(latest_job(db, owner_id))}


@router.post("/facts/backfill", status_code=202)
@require_login
def backfill_start(request: Request, body: BackfillBody, db: DbSession) -> dict[str, Any]:
    """Start a run over the caller's own documents, or continue the open one. Nothing runs twice per document."""
    job = start_job(db, get_current_owner_id(request), _since(body.since))
    if job.status == "running":
        queue_fact_backfill(job.id)
    return {"job": job_to_dict(job)}


@router.post("/facts/backfill/stop")
@require_login
def backfill_stop(request: Request, db: DbSession) -> dict[str, Any]:
    """Stop the caller's running run after the document it is reading now. Start continues it."""
    job = open_job(db, get_current_owner_id(request))
    if job is None:
        raise HTTPException(status_code=404, detail="No open run")
    job.status = "stopped"
    db.commit()
    return {"job": job_to_dict(job)}
