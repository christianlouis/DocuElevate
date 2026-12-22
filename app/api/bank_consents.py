"""Bank accounts through Enable Banking (#1633): own key, consent at the bank, fetch, end.

Read-only, and off until the operator switches it on.  Only the caller's own keys, consents and accounts are
reachable; keys go in but never come out.  Routes that wait for the service hand the work to a thread, because
``require_login`` calls plain ``def`` routes on the event loop.
"""

from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.bank_connections import NoEchoRoute, signed_in
from app.auth import require_login
from app.database import get_db
from app.models import BankConnection
from app.services import bank_connections as common
from app.services import enable_banking as service
from app.services.fints_client import BankError
from app.tasks.bank_consents import fetch_bank_consent


def require_service() -> None:
    """Answer 404 while the operator has not switched the service on."""
    if not service.enabled():
        raise HTTPException(status_code=404, detail="not_enabled")


router = APIRouter(
    prefix="/bank-consents",
    tags=["bank-connections"],
    dependencies=[Depends(require_service)],
    route_class=NoEchoRoute,
)
DbSession = Annotated[Session, Depends(get_db)]


class KeyBody(BaseModel):
    """The caller's own Enable Banking application."""

    application_id: str = Field(min_length=8, max_length=80, pattern=r"^\s*[A-Za-z0-9-]+\s*$")
    private_key: SecretStr = Field(min_length=100, max_length=10000, description="PEM; stored encrypted, never shown")


class StartBody(BaseModel):
    """The bank to connect."""

    bank: str = Field(min_length=1, max_length=200)
    country: str = Field(default="DE", pattern=r"^[A-Z]{2}$")
    psu_type: Literal["personal", "business"] = "personal"


class FinishBody(BaseModel):
    """What the bank's page added to the return address."""

    code: str = Field(min_length=1, max_length=2000)
    state: str = Field(min_length=10, max_length=200)


def _connection(db: Session, owner: str, connection_id: int) -> BankConnection:
    conn = (
        db.query(BankConnection)
        .filter(
            BankConnection.id == connection_id,
            BankConnection.owner_id == owner,
            BankConnection.provider == service.PROVIDER,
        )
        .first()
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    return conn


def _view(db: Session, conn: BankConnection) -> dict[str, Any]:
    return {**common.view(db, conn), "psu_type": common.unseal(conn.state_encrypted).get("psu_type")}


async def _ask(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a call that waits for the service in a thread and turn its refusal into an answer."""
    try:
        return await run_in_threadpool(call, *args, **kwargs)
    except BankError as error:
        raise HTTPException(status_code=409 if error.code == "busy" else 422, detail=error.code) from None


@router.get("")
@require_login
def list_consents(request: Request, db: DbSession) -> dict[str, Any]:
    """Return whose key is used, the return address to register, and the caller's consents."""
    owner = signed_in(request)
    return {
        "key": service.key_source(db, owner),
        "redirect_url": service.redirect_url(),
        "connections": [_view(db, row) for row in service.connections(db, owner)],
    }


@router.put("/key")
@require_login
async def save_key(request: Request, body: KeyBody, db: DbSession) -> dict[str, Any]:
    """Check and store the caller's own application."""
    owner = signed_in(request)
    return await _ask(service.save_key, db, owner, body.application_id, body.private_key.get_secret_value())


@router.delete("/key", status_code=204)
@require_login
def delete_key(request: Request, db: DbSession) -> None:
    """Delete the caller's own application."""
    service.delete_key(db, signed_in(request))


@router.get("/banks")
@require_login
async def list_banks(
    request: Request, db: DbSession, country: Annotated[str, Query(pattern=r"^[A-Z]{2}$")] = "DE"
) -> dict[str, Any]:
    """Return the banks of a country."""
    owner = signed_in(request)

    def banks() -> list[dict[str, Any]]:
        return service.client_for(db, owner).banks(country)

    return {"banks": [{"name": row["name"], "psu_types": row["psu_types"]} for row in await _ask(banks)]}


@router.post("")
@require_login
async def start(request: Request, body: StartBody, db: DbSession) -> dict[str, str]:
    """Begin or renew a consent; the answer is the page to open."""
    owner = signed_in(request)
    return {"url": await _ask(service.start, db, owner, bank=body.bank, country=body.country, psu_type=body.psu_type)}


@router.post("/finish")
@require_login
async def finish(request: Request, body: FinishBody, db: DbSession) -> dict[str, Any]:
    """Take over the consent after the person came back from the bank, and start the first fetch."""
    conn = await _ask(service.finish, db, signed_in(request), body.code, body.state)
    fetch_bank_consent.delay(conn.id)
    return _view(db, conn)


@router.post("/{connection_id}/fetch", status_code=202)
@require_login
def fetch(request: Request, connection_id: int, db: DbSession) -> dict[str, str]:
    """Fetch new lines in the background."""
    conn = _connection(db, signed_in(request), connection_id)
    if conn.status != "active":
        raise HTTPException(status_code=422, detail="consent_expired")
    fetch_bank_consent.delay(conn.id)
    return {"status": "queued"}


@router.delete("/{connection_id}", status_code=204)
@require_login
async def remove(request: Request, connection_id: int, db: DbSession) -> None:
    """End the consent. Accounts and lines already fetched stay."""
    await _ask(service.remove, db, _connection(db, signed_in(request), connection_id))
