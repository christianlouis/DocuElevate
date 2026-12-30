"""Incoming mail over HTTP (#1557): the public endpoint for mail providers and the account's own mail address.

``POST /api/inbound/mail/{provider}`` has no user session. It accepts only requests with the shared secret
``INBOUND_MAIL_SECRET`` and checks it before it reads the body, or with the signature of a provider that signs what it
sends (:mod:`app.services.inbound_providers`). It answers 503 while the secret or a key it needs is not configured.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from limits import parse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app.auth import get_current_user, require_login
from app.config import settings
from app.database import get_db
from app.models import InboundAddress, InboundMail, Tribe
from app.services import inbound_addresses as addresses
from app.services import inbound_mail, inbound_providers, mail_copies
from app.utils.arrival_stamp import pack
from app.utils.i18n import detect_language, translate
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Incoming mail"])
DbSession = Annotated[Session, Depends(get_db)]

PROVIDERS = ("cloudflare", "postmark", "raw", *inbound_providers.PROVIDERS)
RATE = parse("300/minute")
COPY_RATE = parse("5/hour")
RECENT = 50


# ---------------------------------------------------------------------------
# For mail providers
# ---------------------------------------------------------------------------


def _within_rate(request: Request) -> bool:
    """Count one request of this client. A limiter outage never turns mail away; the provider keeps it anyway."""
    if not settings.rate_limiting_enabled:
        return True
    from slowapi.util import get_remote_address

    from app.middleware.rate_limit import _get_auth_limiter

    try:
        return bool(_get_auth_limiter().hit(RATE, "inbound-mail", get_remote_address(request) or "unknown"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Rate limit for incoming mail not checked: %s", type(exc).__name__)
        return True


def _may_ask_for_confirmation(owner: str) -> bool:
    """Bound the confirmation mails one account can make Cloudflare send to addresses of its choice."""
    from app.middleware.rate_limit import _get_auth_limiter

    try:
        return bool(_get_auth_limiter().hit(COPY_RATE, "mail-copy", owner))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Rate limit for mail copies not checked: %s", type(exc).__name__)
        return False


def _presented_secret(request: Request) -> str:
    """The secret of the request: ``X-Inbound-Secret`` or the password of HTTP Basic authentication."""
    if header := request.headers.get("x-inbound-secret"):
        return header
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return ""
    try:
        return base64.b64decode(value.strip(), validate=True).decode("utf-8").partition(":")[2]
    except (binascii.Error, ValueError):
        return ""


def _authenticate(request: Request, provider: str) -> None:
    expected = addresses.shared_secret()
    if not expected or not addresses.address_pattern():
        logger.error("Incoming mail refused: INBOUND_MAIL_SECRET or INBOUND_MAIL_ADDRESS_PATTERN is missing or invalid")
        raise HTTPException(status_code=503, detail="Incoming mail is not configured")
    if provider in inbound_providers.PROVIDERS and not inbound_providers.ready(provider):
        logger.error("Incoming mail refused: the settings for %s are missing or invalid", provider)
        raise HTTPException(status_code=503, detail="This mail provider is not configured")
    if not inbound_providers.needs_shared_secret(provider):
        return
    if not hmac.compare_digest(_presented_secret(request).encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Wrong or missing secret", headers={"WWW-Authenticate": "Basic"})


async def _limited_body(request: Request, limit: int) -> bytes:
    """Read the body, also bounded when the client sends no Content-Length."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="Mail is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _receive(
    provider: str,
    body: bytes,
    recipients: list[str],
    headers: Mapping[str, str],
) -> list[tuple[int, str]]:
    from app.database import SessionLocal
    from app.utils.workdir_capacity import ensure_intake_capacity

    ensure_intake_capacity()
    try:
        if provider == "postmark":
            incoming = inbound_mail.from_postmark(body)
        elif provider == "cloudflare":
            copy = headers.get("x-docuelevate-copy"), headers.get("x-docuelevate-copy-failures")
            incoming = inbound_mail.from_cloudflare(body, recipients, *copy)
        elif provider in inbound_providers.PROVIDERS:
            signed = inbound_providers.adapt(provider, body, headers)
            if signed is None:
                return []
            incoming = signed
        else:
            incoming = inbound_mail.from_raw(body, recipients)
        with SessionLocal() as db:
            mails = [(int(mail.id), str(mail.state)) for mail in inbound_mail.receive(db, incoming)]
        inbound_providers.remember(incoming)
        return mails
    except inbound_providers.BadSignature as exc:
        logger.warning("Incoming mail from %s refused: %s", provider, exc)
        raise HTTPException(status_code=401, detail="Wrong or missing signature") from None
    except inbound_providers.TryAgain as exc:
        logger.warning("Incoming mail from %s not taken now: %s", provider, exc)
        raise HTTPException(status_code=503, detail="Please send this mail again later") from None
    except inbound_providers.MailTooLarge:
        raise HTTPException(status_code=413, detail="Mail is too large") from None
    except inbound_mail.InvalidMail:
        raise HTTPException(status_code=400, detail="No readable mail in this request") from None
    except inbound_mail.HeldMailboxFull:
        raise HTTPException(status_code=503, detail="Too many mails wait for a decision") from None


@router.post("/inbound/mail/{provider}", summary="Receive a mail from a mail provider")
async def receive_mail(request: Request, provider: str) -> dict[str, Any]:
    """Take one mail. Unknown recipients and repeated deliveries also get 200, so the provider stops sending them."""
    if not _within_rate(request):
        raise HTTPException(status_code=429, detail="Too many mails at once", headers={"Retry-After": "60"})
    _authenticate(request, provider)
    if provider not in PROVIDERS:
        raise HTTPException(status_code=404, detail="Unknown mail provider")
    limit = settings.inbound_mail_max_mb * 1024 * 1024
    body = await _limited_body(
        request, min(limit, inbound_providers.MAX_NOTIFICATION) if provider == inbound_providers.SES else limit
    )
    recipients = request.query_params.getlist("recipient")
    mails = await run_in_threadpool(_receive, provider, body, recipients, request.headers)
    for mail_id, state in mails:
        if state == inbound_mail.QUEUED:
            await run_in_threadpool(inbound_mail.enqueue, mail_id)
    return {"status": "accepted" if mails else "ignored", "mails": len(mails)}


@router.post("/inbound/mail/mailgun/mime", summary="Receive a mail from a Mailgun route")
async def receive_mailgun(request: Request) -> dict[str, Any]:
    """The same for Mailgun, which sends the raw mail only to an address that ends in ``mime``."""
    return await receive_mail(request, inbound_providers.MAILGUN)


# ---------------------------------------------------------------------------
# For the account page
# ---------------------------------------------------------------------------


class NewAddress(BaseModel):
    """What a person chooses for a new address."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    with_secret: bool = True
    tribe_id: str | None = Field(default=None, max_length=64)
    kind: Literal["scanner", "shops"] = "scanner"


class CopyTarget(BaseModel):
    """Where copies of the mail go."""

    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=320)


class AddressChange(BaseModel):
    """Settings of an address; fields left out stay as they are."""

    model_config = ConfigDict(extra="forbid")
    allowed_senders: list[str] | None = Field(default=None, max_length=addresses.MAX_SENDERS + 1)
    hold_unknown: bool | None = None
    ai_processing: bool | None = None


class Decision(BaseModel):
    """What happens to a waiting mail."""

    model_config = ConfigDict(extra="forbid")
    decision: Literal["allow", "once", "reject"]


def _owner(request: Request) -> str:
    if not addresses.available():
        raise HTTPException(status_code=404, detail="Mail addresses are not enabled")
    owner = get_current_owner_id(request)
    if not owner or owner == "anonymous":
        raise HTTPException(status_code=401, detail="Sign in first")
    return str(owner)


def _login_email(request: Request, owner: str) -> str:
    user = get_current_user(request)
    return str((user.get("email") if isinstance(user, dict) else None) or owner)


def _problem(request: Request, error: addresses.AddressError) -> HTTPException:
    status = {
        "taken": 409,
        "exists": 409,
        "copy_taken": 409,
        "copy_full": 409,
        "not_tribe_admin": 403,
        "copy_often": 429,
    }.get(error.code, 422)
    return HTTPException(
        status_code=status, detail=translate(f"mail_address.error_{error.code}", detect_language(request))
    )


def _address(db: Session, address_id: int, owner: str) -> InboundAddress:
    address = db.get(InboundAddress, address_id)
    if address is None or not addresses.can_manage(db, address, owner):
        raise HTTPException(status_code=404, detail="Mail address not found")
    return address


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _address_view(db: Session, address: InboundAddress) -> dict[str, Any]:
    tribe = db.get(Tribe, address.tribe_id) if address.tribe_id else None
    return {
        "id": address.id,
        "address": addresses.full_address(str(address.local_part)),
        "name": address.name,
        "has_secret": bool(address.secret_part),
        "tribe": {"id": tribe.id, "name": tribe.name} if tribe else None,
        "allowed_senders": addresses.allowed_senders(address),
        "hold_unknown": bool(address.hold_unknown),
        "ai_processing": addresses.ai_allowed(db, address),
        "kind": address.kind,
        "copy_to": address.copy_to,
        "copy_state": address.copy_state,
    }


def _state(db: Session, owner: str, email: str) -> dict[str, Any]:
    from app.views.tribe_manage import managed_tribes

    own = addresses.manageable(db, owner)
    taken = {address.tribe_id for address in own if address.kind == mail_copies.SCANNER}
    ids = [address.id for address in own]
    base = db.query(InboundMail).filter(InboundMail.address_id.in_(ids))
    # Everything that waits, then the latest others: a decision must never slip off the list.
    held = base.filter(InboundMail.state == inbound_mail.HELD).order_by(InboundMail.id.desc()).all()
    rest = base.filter(InboundMail.state != inbound_mail.HELD).order_by(InboundMail.id.desc()).limit(RECENT).all()
    mails = [*held, *rest]
    documents = inbound_mail.documents_of(db, [int(mail.id) for mail in mails], owner)
    return {
        "addresses": [_address_view(db, address) for address in own],
        "can_create_own": None not in taken,
        "can_create_shops": mail_copies.available() and all(one.kind != mail_copies.SHOPS for one in own),
        "tribes": [tribe for tribe in managed_tribes(db, owner) if tribe["id"] not in taken],
        "email": email if "@" in email else "",
        "pattern": addresses.address_pattern(),
        "keep_days": inbound_mail.KEEP_DAYS,
        "mails": [
            {
                "id": mail.id,
                "address_id": mail.address_id,
                "sender": mail.sender,
                "subject": mail.subject,
                "state": mail.state,
                "reason": mail.hold_reason if mail.state == inbound_mail.HELD else mail.error,
                "copy": mail.copy_result,
                "received_at": _iso(mail.received_at),
                "documents": documents[int(mail.id)],
            }
            for mail in mails
        ],
    }


@router.get("/mail-address", summary="Own mail addresses and the latest mails")
@require_login
def get_mail_addresses(request: Request, response: Response, db: DbSession) -> dict[str, Any]:
    """Return the addresses the person manages, what they can still set up and the mails that arrived."""
    response.headers["Cache-Control"] = "no-store"
    owner = _owner(request)
    return _state(db, owner, _login_email(request, owner))


@router.get("/mail-address/available", summary="Check whether a name is free")
@require_login
def check_name(request: Request, db: DbSession, name: str, tribe_id: str | None = None) -> dict[str, Any]:
    """Check a name without a random part; a taken one comes with a free suggestion."""
    owner = _owner(request)
    if tribe_id is not None and tribe_id not in addresses.admin_tribe_ids(db, owner):
        raise _problem(request, addresses.AddressError("not_tribe_admin"))
    try:
        value = addresses.clean_name(name)
    except addresses.AddressError as exc:
        raise _problem(request, exc) from None
    free = addresses.is_free(db, value, owner, tribe_id)
    return {"available": free, "suggestion": None if free else addresses.suggest(db, value, owner, tribe_id)}


@router.post("/mail-address", status_code=201, summary="Set up a mail address")
@require_login
def create_address(request: Request, body: NewAddress, db: DbSession) -> dict[str, Any]:
    """Create the own address or the one of a Tribe the person administers. The login address may send at once."""
    owner = _owner(request)
    if body.kind == mail_copies.SHOPS and not mail_copies.available():
        raise HTTPException(status_code=404, detail="Addresses for shops are not enabled")
    email = _login_email(request, owner)
    try:
        senders = addresses.clean_senders([email])
    except addresses.AddressError:
        senders = []
    try:
        address = addresses.create(
            db, owner, body.name, with_secret=body.with_secret, tribe_id=body.tribe_id, senders=senders, kind=body.kind
        )
    except addresses.AddressError as exc:
        raise _problem(request, exc) from None
    return _address_view(db, address)


@router.patch("/mail-address/{address_id}", summary="Change a mail address")
@require_login
def change_address(request: Request, address_id: int, body: AddressChange, db: DbSession) -> dict[str, Any]:
    """Change the allowed senders, the check of unknown senders or the AI switch."""
    address = _address(db, address_id, _owner(request))
    if body.allowed_senders is not None:
        try:
            address.allowed_senders = json.dumps(addresses.clean_senders(body.allowed_senders))
        except addresses.AddressError as exc:
            raise _problem(request, exc) from None
    if body.hold_unknown is not None:
        address.hold_unknown = body.hold_unknown
    if body.ai_processing is not None:
        addresses.set_ai_allowed(db, address, body.ai_processing)
    db.commit()
    return _address_view(db, address)


@router.post("/mail-address/{address_id}/rotate", summary="Give a mail address a new random part")
@require_login
def rotate_address(request: Request, address_id: int, db: DbSession) -> dict[str, Any]:
    """Replace the random part. The former address stops working at once."""
    return _address_view(db, addresses.rotate(db, _address(db, address_id, _owner(request))))


@router.delete("/mail-address/{address_id}", status_code=204, summary="Give up a mail address")
@require_login
def delete_address(request: Request, address_id: int, db: DbSession) -> None:
    """Remove the address and its waiting mails. Documents that came in through it stay."""
    addresses.remove(db, _address(db, address_id, _owner(request)))


def _copy_address(request: Request, db: Session, address_id: int) -> InboundAddress:
    """The person's own address for shops. Where its copies go is nobody else's business."""
    address = _address(db, address_id, _owner(request))
    if address.kind != mail_copies.SHOPS or not mail_copies.available():
        raise HTTPException(status_code=404, detail="Mail address not found")
    return address


def _cloudflare_problem(request: Request, error: mail_copies.CloudflareError) -> HTTPException:
    logger.warning("Copy of a mail address not changed: %s", error)
    return HTTPException(status_code=502, detail=translate("mail_address.error_copy_service", detect_language(request)))


@router.put("/mail-address/{address_id}/copy", summary="Send a copy of every mail to an own mailbox")
@require_login
def set_copy(request: Request, address_id: int, body: CopyTarget, db: DbSession) -> dict[str, Any]:
    """Choose the mailbox. Copies start once its owner has clicked the link in a mail from Cloudflare."""
    address = _copy_address(request, db, address_id)
    owner = str(address.owner_id)
    if not _may_ask_for_confirmation(owner):
        raise _problem(request, addresses.AddressError("copy_often"))
    try:
        mail_copies.set_copy(db, address, body.email, _login_email(request, owner))
    except addresses.AddressError as exc:
        raise _problem(request, exc) from None
    except mail_copies.CloudflareError as exc:
        raise _cloudflare_problem(request, exc) from None
    mail_copies.request_sync()
    return _address_view(db, address)


@router.post("/mail-address/{address_id}/copy/check", summary="Check whether the mailbox is confirmed")
@require_login
def check_copy(request: Request, address_id: int, db: DbSession) -> dict[str, Any]:
    """Ask Cloudflare whether the owner of the mailbox has confirmed it, or start again after failed copies."""
    address = _copy_address(request, db, address_id)
    before = address.copy_state
    try:
        mail_copies.resume(db, address)
        mail_copies.refresh(db, address)
    except mail_copies.CloudflareError as exc:
        raise _cloudflare_problem(request, exc) from None
    if address.copy_state != before:
        mail_copies.request_sync()
    return _address_view(db, address)


@router.delete("/mail-address/{address_id}/copy", summary="Send no more copies")
@require_login
def stop_copy(request: Request, address_id: int, db: DbSession) -> dict[str, Any]:
    """Stop the copies. The mailbox is also removed at Cloudflare when nothing else uses it."""
    address = _address(db, address_id, _owner(request))
    mail_copies.stop_copy(db, address)
    mail_copies.request_sync()
    return _address_view(db, address)


@router.post("/mail-address/mails/{mail_id}/decision", summary="Decide about a waiting mail")
@require_login
def decide_mail(request: Request, mail_id: int, body: Decision, db: DbSession) -> dict[str, Any]:
    """Let a waiting mail in, with or without allowing its sender from now on, or turn it away."""
    owner = _owner(request)
    mail = db.get(InboundMail, mail_id)
    if mail is None or mail.address_id is None:
        raise HTTPException(status_code=404, detail="Mail not found")
    _address(db, int(mail.address_id), owner)
    if mail.state not in {inbound_mail.HELD, inbound_mail.FAILED}:
        raise HTTPException(status_code=409, detail="This mail does not wait for a decision")
    start = inbound_mail.decide(db, mail, body.decision)
    inbound_mail.close_question(db, mail, owner)
    db.commit()
    state = str(mail.state)
    if start:
        inbound_mail.enqueue(mail_id)
    return {"id": mail_id, "state": state}


@router.get("/files/{file_id}/mail", summary="Download the mail a document arrived with", response_model=None)
@require_login
def download_mail(
    request: Request,
    file_id: int,
    db: DbSession,
    stamped: bool = Query(False, description="Together with its time stamp in one ASiC-S container"),
) -> FileResponse:
    """Return the original mail as an ``.eml`` file, for the owner of all documents that came out of it."""
    mail = inbound_mail.mail_of_document(db, file_id, get_current_owner_id(request))
    path = inbound_mail.raw_file(mail) if mail else None
    if path is None:
        raise HTTPException(status_code=404, detail="No mail for this document")
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}
    if stamped:
        stamp = inbound_mail.stamp_of_mail(db, mail)
        package = pack(path, f"mail-{file_id}.eml", str(stamp.sha256), bytes(stamp.token)) if stamp else None
        if package is None:
            raise HTTPException(status_code=404, detail="No time stamp that fits this mail")
        return FileResponse(
            package,
            media_type="application/vnd.etsi.asic-s+zip",
            filename=f"mail-{file_id}.asics",
            headers=headers,
            background=BackgroundTask(package.unlink, missing_ok=True),
        )
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"mail-{file_id}.eml",
        headers=headers,
    )
