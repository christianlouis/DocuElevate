"""Bank connections over FinTS (#1633): connect, fetch lines, approve, remove, and read the fetched lines.

Read-only: there is no route and no code for a transfer (see ``app/services/fints_client.py``). The PIN comes with
each request that talks to the bank; it is kept (encrypted) only when the person asks for it. Only the caller's own connections and accounts are reachable.
``require_login`` calls plain ``def`` routes on the event loop, so the routes that wait for a bank are ``async`` and
hand the work to a thread themselves.
"""

import logging
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth import require_login
from app.database import get_db
from app.models import BankConnection, FinancialAccount
from app.services import bank_connections as service
from app.services.fints_client import BankError
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)


def require_fints() -> None:
    """Answer 404 while no product registration number is set."""
    if not service.enabled():
        raise HTTPException(status_code=404, detail="not_enabled")


class NoEchoRoute(APIRoute):
    """FastAPI repeats the rejected input in a 422 answer. Here that input can be the PIN, so it is removed."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        """Wrap the normal handler."""
        handle = super().get_route_handler()

        async def without_input(request: Request) -> Any:
            try:
                return await handle(request)
            except RequestValidationError as error:
                kept = [{key: value for key, value in item.items() if key != "input"} for item in error.errors()]
                raise RequestValidationError(kept) from None

        return without_input


router = APIRouter(
    prefix="/bank-connections",
    tags=["bank-connections"],
    dependencies=[Depends(require_fints)],
    route_class=NoEchoRoute,
)
DbSession = Annotated[Session, Depends(get_db)]
Pin = Annotated[SecretStr, Field(min_length=1, max_length=64, description="Online banking PIN")]
KeepPin = Annotated[bool, Field(description="Keep the PIN encrypted for the next fetches, if the operator allows it")]


class ConnectBody(BaseModel):
    """A new bank sign-in."""

    bank_code: str = Field(max_length=42, description="Bank code (BLZ) or a German IBAN of this bank")
    server_url: str | None = Field(default=None, max_length=300, description="FinTS address, only for unknown banks")
    login: str = Field(min_length=1, max_length=60)
    customer_id: str | None = Field(default=None, max_length=60)
    pin: Pin
    keep_pin: KeepPin = False


class FetchBody(BaseModel):
    """Fetch new lines; method and medium answer an earlier question. Without a PIN the kept one is used."""

    pin: Pin | None = None
    keep_pin: KeepPin = False
    method: str | None = Field(default=None, max_length=10)
    medium: str | None = Field(default=None, max_length=64)


class ApproveBody(BaseModel):
    """Continue after an approval in the banking app (no TAN) or with a TAN."""

    pin: Pin | None = None
    keep_pin: KeepPin = False
    tan: SecretStr | None = Field(default=None, max_length=99)


class AccountBody(BaseModel):
    """What to fetch for one account."""

    fetch_statements: bool


def signed_in(request: Request) -> str:
    """Return the caller's id."""
    owner = get_current_owner_id(request)
    if not owner:
        raise HTTPException(status_code=401, detail="Not signed in")
    return owner


def _connection(db: Session, owner: str, connection_id: int) -> BankConnection:
    conn = (
        db.query(BankConnection)
        .filter(
            BankConnection.id == connection_id,
            BankConnection.owner_id == owner,
            BankConnection.provider == "fints",
        )
        .first()
    )
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    return conn


def _refuse(error: BankError) -> HTTPException:
    return HTTPException(status_code=409 if error.code == "busy" else 422, detail=error.code)


def _pin(db: Session, conn: BankConnection, given: SecretStr | None) -> str:
    pin = given.get_secret_value() if given else service.stored_pin(db, conn)
    if not pin:
        raise HTTPException(status_code=422, detail="pin_needed")
    return pin


def _answer(db: Session, conn: BankConnection | None, step: dict[str, Any]) -> dict[str, Any]:
    return {"connection": service.view(db, conn) if conn is not None else None, "step": step}


@router.get("")
@require_login
def list_connections(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the caller's bank connections with their accounts."""
    owner = signed_in(request)
    rows = (
        db.query(BankConnection)
        .filter(BankConnection.owner_id == owner, BankConnection.provider == "fints")
        .order_by(BankConnection.id)
        .all()
    )
    if not service.pin_storage_allowed():
        for row in rows:
            service.stored_pin(db, row)  # deletes what may no longer be kept
    return {
        "connections": [service.view(db, row) for row in rows],
        "pin_storage_allowed": service.pin_storage_allowed(),
    }


@router.get("/bank")
@require_login
def find_bank(request: Request, code: Annotated[str, Query(max_length=42)]) -> dict[str, Any]:
    """Return the bank for a bank code. ``known`` is false when the server address has to be typed."""
    signed_in(request)
    bank_code = service.bank_code_of(code)
    if not bank_code:
        raise HTTPException(status_code=422, detail="code_invalid")
    name = service.bank_list().get(bank_code, (None, None))[0]
    return {"bank_code": bank_code, "name": name, "known": name is not None}


@router.post("")
@require_login
async def connect(request: Request, body: ConnectBody, db: DbSession) -> dict[str, Any]:
    """Sign in to a bank for the first time and fetch the last 90 days."""
    owner = signed_in(request)
    code = service.bank_code_of(body.bank_code)
    if not code:
        raise HTTPException(status_code=422, detail="code_invalid")
    try:
        conn, step = await run_in_threadpool(
            service.connect,
            db,
            owner,
            code=code,
            server_url=body.server_url,
            login=body.login.strip(),
            customer_id=(body.customer_id or "").strip() or None,
            pin=body.pin.get_secret_value(),
            keep_pin=body.keep_pin,
        )
    except BankError as error:
        raise _refuse(error) from None
    return _answer(db, conn, step)


@router.post("/{connection_id}/fetch")
@require_login
async def fetch(request: Request, connection_id: int, body: FetchBody, db: DbSession) -> dict[str, Any]:
    """Sign in and fetch new lines."""
    conn = _connection(db, signed_in(request), connection_id)
    try:
        step = await run_in_threadpool(
            service.fetch,
            db,
            conn,
            _pin(db, conn, body.pin),
            method=body.method,
            medium=body.medium,
            keep_pin=body.keep_pin,
        )
    except BankError as error:
        raise _refuse(error) from None
    return _answer(db, conn, step)


@router.post("/{connection_id}/approve")
@require_login
async def approve(request: Request, connection_id: int, body: ApproveBody, db: DbSession) -> dict[str, Any]:
    """Ask the bank whether the approval arrived, or hand in a TAN, and go on."""
    conn = _connection(db, signed_in(request), connection_id)
    tan = body.tan.get_secret_value().strip() if body.tan else None
    try:
        step = await run_in_threadpool(service.approve, db, conn, _pin(db, conn, body.pin), tan, keep_pin=body.keep_pin)
    except BankError as error:
        raise _refuse(error) from None
    return _answer(db, conn, step)


@router.delete("/{connection_id}", status_code=204)
@require_login
def remove(request: Request, connection_id: int, db: DbSession) -> None:
    """Delete the sign-in. Accounts and lines already fetched stay."""
    service.remove(db, _connection(db, signed_in(request), connection_id))


@router.delete("/{connection_id}/pin", status_code=204)
@require_login
def forget_pin(request: Request, connection_id: int, db: DbSession) -> None:
    """Delete the kept PIN; the connection stays."""
    service.forget_pin(db, _connection(db, signed_in(request), connection_id))


@router.patch("/{connection_id}/accounts/{account_id}")
@require_login
def update_account(
    request: Request, connection_id: int, account_id: int, body: AccountBody, db: DbSession
) -> dict[str, Any]:
    """Switch fetching the bank's PDF statements for one account on or off."""
    conn = _connection(db, signed_in(request), connection_id)
    account = (
        db.query(FinancialAccount)
        .filter(
            FinancialAccount.id == account_id,
            FinancialAccount.owner_id == conn.owner_id,
            FinancialAccount.bank_connection_id == conn.id,
        )
        .first()
    )
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found")
    account.fetch_statements = body.fetch_statements
    db.commit()
    return service.view(db, conn)
