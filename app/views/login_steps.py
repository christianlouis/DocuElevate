"""The second step of a password sign-in, and the sign-in with a passkey (#1710)."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.api.account_security import PASSKEY_LOGIN_KEY
from app.auth import SECOND_FACTOR_KEY, SECOND_FACTOR_PATH, _record_login_event, finish_local_login
from app.middleware.rate_limit import check_auth_rate_limit
from app.models import LocalUser
from app.services import login_tickets, passkeys, second_factor
from app.views.base import APIRouter, get_db, settings, templates

router = APIRouter()


def _back_to_login(error_key: str) -> RedirectResponse:
    return RedirectResponse(url=f"/login?error_key={error_key}", status_code=302)


def _page(request: Request, wrong_code: bool = False) -> Any:
    return templates.TemplateResponse(
        "login_second_factor.html",
        {"request": request, "app_version": settings.version, "wrong_code": wrong_code},
        status_code=400 if wrong_code else 200,
        headers={"Cache-Control": "no-store"},
    )


def _account_of(db: Session, ticket: Any) -> LocalUser | None:
    """Return the account that waits for its second step, if it may still sign in."""
    if ticket is None or not settings.auth_enabled or not settings.multi_user_enabled:
        return None
    return db.query(LocalUser).filter(LocalUser.id == ticket.local_user_id, LocalUser.is_active.is_(True)).first()


@router.get(SECOND_FACTOR_PATH, include_in_schema=False)
def second_factor_page(request: Request, db: Session = Depends(get_db)) -> Any:
    """Ask for the code after the password was right."""
    ticket = login_tickets.find(db, request.session.get(SECOND_FACTOR_KEY), login_tickets.SECOND_FACTOR)
    if _account_of(db, ticket) is None:
        return _back_to_login("auth.second_factor_expired")
    return _page(request)


@router.post(SECOND_FACTOR_PATH, include_in_schema=False)
async def second_factor_submit(
    request: Request, code: str = Form("", max_length=40), db: Session = Depends(get_db)
) -> Any:
    """Check the code and finish the sign-in."""
    if check_auth_rate_limit(request) is not None:
        return _back_to_login("auth.too_many_attempts")
    ticket = login_tickets.find(db, request.session.get(SECOND_FACTOR_KEY), login_tickets.SECOND_FACTOR)
    account = _account_of(db, ticket)
    if ticket is None or account is None or not login_tickets.count_attempt(db, ticket):
        return _back_to_login("auth.second_factor_expired")
    method = second_factor.check(db, int(account.id), code)
    if method is None:
        _record_login_event(db, request, str(account.email), success=False, detail="wrong_second_factor")
        return _page(request, wrong_code=True)
    request.session.pop(SECOND_FACTOR_KEY, None)
    if not login_tickets.use_up(db, ticket):
        return _back_to_login("auth.second_factor_expired")
    return await finish_local_login(request, db, account, method=f"local+{method}")


@router.post("/login/passkey", include_in_schema=False)
async def passkey_submit(request: Request, credential: str = Form(""), db: Session = Depends(get_db)) -> Any:
    """Check the answer of the passkey and sign in. The device already checked the person, so no second step follows."""
    if check_auth_rate_limit(request) is not None:
        return _back_to_login("auth.too_many_attempts")
    ticket = request.session.pop(PASSKEY_LOGIN_KEY, None)
    here = passkeys.site(request)
    account = passkeys.finish_login(db, here, ticket, credential) if here and passkeys.available(request) else None
    if account is None or not account.is_active:
        _record_login_event(
            db,
            request,
            str(account.email) if account else "unknown",
            success=False,
            method="passkey",
            detail="passkey_refused",
        )
        return _back_to_login("auth.passkey_failed")
    request.session.pop(SECOND_FACTOR_KEY, None)
    return await finish_local_login(request, db, account, method="passkey")
