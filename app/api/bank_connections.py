"""Bank connections over FinTS (#1633): connect, fetch lines, approve, remove, and read the fetched lines.

Read-only: there is no route and no code for a transfer (see ``app/services/fints_client.py``). The PIN comes with
each request that talks to the bank and is not stored. Only the caller's own connections and accounts are reachable.
``require_login`` calls plain ``def`` routes on the event loop, so the routes that wait for a bank are ``async`` and
hand the work to a thread themselves.
"""

import logging
import re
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


class _NoEchoRoute(APIRoute):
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
    route_class=_NoEchoRoute,
)
DbSession = Annotated[Session, Depends(get_db)]
Pin = Annotated[SecretStr, Field(min_length=1, max_length=64, description="Online banking PIN; used once, not stored")]


class ConnectBody(BaseModel):
    """A new bank sign-in."""

    bank_code: str = Field(max_length=42, description="Bank code (BLZ) or a German IBAN of this bank")
    server_url: str | None = Field(default=None, max_length=300, description="FinTS address, only for unknown banks")
    login: str = Field(min_length=1, max_length=60)
    customer_id: str | None = Field(default=None, max_length=60)
    pin: Pin


class FetchBody(BaseModel):
    """Fetch new lines; method and medium answer an earlier question."""

    pin: Pin
    method: str | None = Field(default=None, max_length=10)
    medium: str | None = Field(default=None, max_length=64)


class ApproveBody(BaseModel):
    """Continue after an approval in the banking app (no TAN) or with a TAN."""

    pin: Pin
    tan: SecretStr | None = Field(default=None, max_length=99)


def _owner(request: Request) -> str:
    owner = get_current_owner_id(request)
    if not owner:
        raise HTTPException(status_code=401, detail="Not signed in")
    return owner


def _connection(db: Session, owner: str, connection_id: int) -> BankConnection:
    conn = db.query(BankConnection).filter(BankConnection.id == connection_id, BankConnection.owner_id == owner).first()
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    return conn


def _refuse(error: BankError) -> HTTPException:
    return HTTPException(status_code=409 if error.code == "busy" else 422, detail=error.code)


def _answer(db: Session, conn: BankConnection | None, step: dict[str, Any]) -> dict[str, Any]:
    return {"connection": service.view(db, conn) if conn is not None else None, "step": step}


@router.get("")
@require_login
def list_connections(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the caller's bank connections with their accounts."""
    owner = _owner(request)
    rows = db.query(BankConnection).filter(BankConnection.owner_id == owner).order_by(BankConnection.id).all()
    return {"connections": [service.view(db, row) for row in rows]}


@router.get("/bank")
@require_login
def find_bank(request: Request, code: Annotated[str, Query(max_length=42)]) -> dict[str, Any]:
    """Return the bank for a bank code. ``known`` is false when the server address has to be typed."""
    _owner(request)
    bank_code = service.bank_code_of(code)
    if not bank_code:
        raise HTTPException(status_code=422, detail="code_invalid")
    name = service.bank_list().get(bank_code, (None, None))[0]
    return {"bank_code": bank_code, "name": name, "known": name is not None}


@router.post("")
@require_login
async def connect(request: Request, body: ConnectBody, db: DbSession) -> dict[str, Any]:
    """Sign in to a bank for the first time and fetch the last 90 days."""
    owner = _owner(request)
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
        )
    except BankError as error:
        raise _refuse(error) from None
    return _answer(db, conn, step)


@router.post("/{connection_id}/fetch")
@require_login
async def fetch(request: Request, connection_id: int, body: FetchBody, db: DbSession) -> dict[str, Any]:
    """Sign in and fetch new lines."""
    conn = _connection(db, _owner(request), connection_id)
    try:
        step = await run_in_threadpool(
            service.fetch, db, conn, body.pin.get_secret_value(), method=body.method, medium=body.medium
        )
    except BankError as error:
        raise _refuse(error) from None
    return _answer(db, conn, step)


@router.post("/{connection_id}/approve")
@require_login
async def approve(request: Request, connection_id: int, body: ApproveBody, db: DbSession) -> dict[str, Any]:
    """Ask the bank whether the approval arrived, or hand in a TAN, and go on."""
    conn = _connection(db, _owner(request), connection_id)
    tan = body.tan.get_secret_value().strip() if body.tan else None
    try:
        step = await run_in_threadpool(service.approve, db, conn, body.pin.get_secret_value(), tan)
    except BankError as error:
        raise _refuse(error) from None
    return _answer(db, conn, step)


@router.delete("/{connection_id}", status_code=204)
@require_login
def remove(request: Request, connection_id: int, db: DbSession) -> None:
    """Delete the sign-in. Accounts and lines already fetched stay."""
    service.remove(db, _connection(db, _owner(request), connection_id))


@router.get("/accounts/{account_id}/lines")
@require_login
def list_lines(
    request: Request, account_id: int, db: DbSession, month: Annotated[str | None, Query(max_length=7)] = None
) -> dict[str, Any]:
    """Return the lines of one month (default: the newest month with lines) and the months that have lines."""
    owner = _owner(request)
    account = (
        db.query(FinancialAccount).filter(FinancialAccount.id == account_id, FinancialAccount.owner_id == owner).first()
    )
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found")
    if month is not None and not re.fullmatch(r"(19|20|21)\d\d-(0[1-9]|1[0-2])", month):
        raise HTTPException(status_code=422, detail="Month must be YYYY-MM")
    months = service.months_with_lines(db, account)
    chosen = month or (months[0] if months else None)
    return {
        "months": months,
        "month": chosen,
        "lines": service.lines_of_month(db, account, chosen) if chosen else [],
    }
