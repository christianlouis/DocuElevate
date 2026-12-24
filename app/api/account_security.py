"""Second factor and passkeys of the own account (#1710).

Only a signed-in browser can use these routes, never an API token, and every change asks for the password again: a
browser left open must not be enough to add a passkey or to remove the second factor.
"""

from __future__ import annotations

from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.middleware.audit_log import get_client_ip
from app.middleware.rate_limit import require_auth_rate_limit
from app.models import LocalUser, LocalUserPasskey
from app.services import passkeys, second_factor
from app.services.second_factor import SecondFactorError
from app.utils.audit_service import record_event
from app.utils.local_auth import verify_password
from app.utils.user_scope import _owner_id_from_user

router = APIRouter(tags=["account-security"])

DbSession = Annotated[Session, Depends(get_db)]

#: Session keys of the tickets for a started passkey sign-in and a started new passkey.
PASSKEY_LOGIN_KEY = "passkey_login_ticket"
PASSKEY_NEW_KEY = "passkey_new_ticket"


class PasswordBody(BaseModel):
    """The password of the signed-in person, asked again before a change."""

    password: str = Field(max_length=128)


class CodeBody(BaseModel):
    """A code from the authenticator app."""

    code: str = Field(max_length=40)


class NewPasskeyBody(BaseModel):
    """The browser's answer to the registration options."""

    credential: dict[str, Any]
    name: str = Field(default="", max_length=80)


def _refuse(code: str, status_code: int = status.HTTP_409_CONFLICT) -> NoReturn:
    raise HTTPException(status_code=status_code, detail=code)


def _signed_in(request: Request) -> dict[str, Any]:
    user = get_current_user(request) if settings.auth_enabled else None
    if not isinstance(user, dict):
        _refuse("not_signed_in", status.HTTP_401_UNAUTHORIZED)
    if user.get("_api_token_id"):
        _refuse("browser_only", status.HTTP_403_FORBIDDEN)
    return user


SignedIn = Annotated[dict[str, Any], Depends(_signed_in)]


def _find_account(db: Session, user: dict[str, Any]) -> LocalUser | None:
    if not settings.multi_user_enabled:
        return None
    return (
        db.query(LocalUser).filter(LocalUser.email == _owner_id_from_user(user), LocalUser.is_active.is_(True)).first()
    )


def _own_account(user: SignedIn, db: DbSession) -> LocalUser:
    account = _find_account(db, user)
    if account is None:
        _refuse("no_local_account", status.HTTP_403_FORBIDDEN)
    return account


OwnAccount = Annotated[LocalUser, Depends(_own_account)]


def _confirmed_account(
    body: PasswordBody, account: OwnAccount, _limit: Annotated[None, Depends(require_auth_rate_limit)]
) -> LocalUser:
    if not verify_password(body.password, str(account.hashed_password)):
        _refuse("wrong_password", status.HTTP_403_FORBIDDEN)
    return account


ConfirmedAccount = Annotated[LocalUser, Depends(_confirmed_account)]


def _record(db: Session, request: Request, account: LocalUser, action: str) -> None:
    record_event(
        db,
        action=action,
        user=str(account.email),
        resource_type="user",
        resource_id=str(account.email),
        ip_address=get_client_ip(request),
        severity="warning",
    )


def _passkey(row: LocalUserPasskey) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
    }


@router.get("/account/security", summary="Second factor and passkeys of the own account")
def get_security(request: Request, user: SignedIn, db: DbSession) -> dict[str, Any]:
    """Return what is set up. ``local_account`` is false for people who sign in through another provider."""
    account = _find_account(db, user)
    if account is None:
        return {"local_account": False}
    account_id = int(account.id)
    return {
        "local_account": True,
        "totp_enabled": second_factor.is_on(db, account_id),
        "recovery_codes_left": second_factor.recovery_codes_left(db, account_id),
        "passkeys_available": passkeys.available(request),
        "passkeys": [_passkey(row) for row in passkeys.of_user(db, account_id)],
    }


@router.post("/account/security/totp/start", summary="Start setting up an authenticator app")
def start_totp(account: ConfirmedAccount, db: DbSession) -> dict[str, str]:
    """Return the secret and its QR code. The second factor is on only after the first code."""
    from app.api.qr_auth import _generate_qr_svg

    try:
        secret, address = second_factor.start(db, account)
    except SecondFactorError as exc:
        _refuse(exc.code)
    return {"secret": secret, "qr_code": _generate_qr_svg(address)}


@router.post(
    "/account/security/totp/confirm",
    summary="Switch the second factor on with a first code",
    dependencies=[Depends(require_auth_rate_limit)],
)
def confirm_totp(request: Request, body: CodeBody, account: OwnAccount, db: DbSession) -> dict[str, list[str]]:
    """Return the recovery codes. They are never shown again."""
    try:
        codes = second_factor.confirm(db, int(account.id), body.code)
    except SecondFactorError as exc:
        _refuse(exc.code, 422 if exc.code == "wrong_code" else status.HTTP_409_CONFLICT)
    _record(db, request, account, "second_factor.enabled")
    return {"recovery_codes": codes}


@router.post("/account/security/totp/disable", summary="Switch the second factor off")
def disable_totp(request: Request, account: ConfirmedAccount, db: DbSession) -> dict[str, bool]:
    """Remove the authenticator app and the recovery codes. Passkeys stay."""
    second_factor.switch_off(db, int(account.id))
    db.commit()
    _record(db, request, account, "second_factor.disabled")
    return {"totp_enabled": False}


@router.post("/account/security/recovery-codes", summary="Replace the recovery codes")
def renew_recovery_codes(request: Request, account: ConfirmedAccount, db: DbSession) -> dict[str, list[str]]:
    """Return new recovery codes; the old ones stop working."""
    if not second_factor.is_on(db, int(account.id)):
        _refuse("not_on")
    codes = second_factor.new_recovery_codes(db, int(account.id))
    _record(db, request, account, "second_factor.recovery_codes_renewed")
    return {"recovery_codes": codes}


@router.post("/account/security/passkeys/options", summary="Start adding a passkey")
def new_passkey_options(request: Request, account: ConfirmedAccount, db: DbSession) -> dict[str, Any]:
    """Return the options for ``navigator.credentials.create``."""
    here = passkeys.site(request)
    if here is None:
        _refuse("no_passkeys_here")
    if len(passkeys.of_user(db, int(account.id))) >= passkeys.MAX_PASSKEYS:
        _refuse("too_many")
    request.session[PASSKEY_NEW_KEY], options = passkeys.start_registration(db, here, account)
    return options


@router.post(
    "/account/security/passkeys",
    summary="Store a new passkey",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_auth_rate_limit)],
)
def add_passkey(request: Request, body: NewPasskeyBody, account: OwnAccount, db: DbSession) -> dict[str, Any]:
    """Check the browser's answer and store the public key."""
    here = passkeys.site(request)
    ticket = request.session.pop(PASSKEY_NEW_KEY, None)
    name = body.name.strip() or "Passkey"
    row = passkeys.finish_registration(db, here, account, ticket, body.credential, name) if here else None
    if row is None:
        _refuse("not_accepted", 422)
    _record(db, request, account, "passkey.added")
    return _passkey(row)


@router.post("/account/security/passkeys/{passkey_id}/remove", summary="Remove a passkey")
def remove_passkey(request: Request, passkey_id: int, account: ConfirmedAccount, db: DbSession) -> dict[str, bool]:
    """Remove one of the own passkeys."""
    removed = (
        db.query(LocalUserPasskey)
        .filter(LocalUserPasskey.id == passkey_id, LocalUserPasskey.local_user_id == account.id)
        .delete(synchronize_session=False)
    )
    db.commit()
    if not removed:
        _refuse("not_found", status.HTTP_404_NOT_FOUND)
    _record(db, request, account, "passkey.removed")
    return {"removed": True}


@router.post(
    "/auth/passkey/options", summary="Start a sign-in with a passkey", dependencies=[Depends(require_auth_rate_limit)]
)
def passkey_login_options(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the options for ``navigator.credentials.get``. Public, and the same for everybody."""
    here = passkeys.site(request)
    if here is None or not passkeys.available(request):
        _refuse("no_passkeys_here", status.HTTP_404_NOT_FOUND)
    request.session[PASSKEY_LOGIN_KEY], options = passkeys.start_login(db, here)
    return options
