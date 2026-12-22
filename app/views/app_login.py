"""App sign-in with a code from the mail, and the way to the app store (#1595)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

from fastapi import BackgroundTasks, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.middleware.audit_log import get_client_ip
from app.middleware.rate_limit import require_auth_rate_limit
from app.services import app_welcome, member_app_login
from app.utils.i18n import detect_language
from app.views.base import APIRouter, get_db, settings, templates

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _page(request: Request, state: str, status_code: int = 200, **context: Any) -> Any:
    return templates.TemplateResponse(
        "app_login.html",
        {"request": request, "app_version": settings.version, "state": state, **context},
        status_code=status_code,
        headers=_NO_STORE,
    )


def _form_state(request: Request) -> str:
    """The code works only inside the app: its sign-in window leaves the way back in the session."""
    return "form" if request.session.get("mobile_redirect_uri") else "open_app"


def _device_name(request: Request) -> str:
    match = re.search(r"iPhone|iPad|Android", request.headers.get("user-agent", ""))
    return match.group(0) if match else "App"


@router.get("/go/app/{token}", include_in_schema=False)
def go_to_app(token: str, db: Session = Depends(get_db)) -> RedirectResponse:
    """Note the first click and continue to the app store. The answer is the same for every token."""
    app_welcome.record_click(db, token[:128])
    return RedirectResponse(url=settings.mobile_app_url or "/", status_code=302, headers=_NO_STORE)


@router.get("/app-login", include_in_schema=False)
def code_page(request: Request) -> Any:
    """Show the field for the code."""
    if not app_welcome.is_offered():
        return RedirectResponse(url="/login", status_code=302)
    return _page(request, _form_state(request))


@router.post("/app-login", include_in_schema=False, dependencies=[Depends(require_auth_rate_limit)])
def sign_in_with_code(
    request: Request, background: BackgroundTasks, code: str = Form("", max_length=40), db: Session = Depends(get_db)
) -> Any:
    """Sign the app in as the member the code was sent to. The browser itself gets no session."""
    redirect_uri = request.session.get("mobile_redirect_uri")
    if not redirect_uri:
        return _page(request, "open_app", 400)
    device = _device_name(request)
    result = app_welcome.claim_code(db, code, device, get_client_ip(request))
    if result is None:
        return _page(request, "form", 400, wrong_code=True)
    request.session.pop("mobile_redirect_uri", None)
    background.add_task(
        member_app_login.notify_member,
        result["owner_id"],
        result["connected_by"],
        result["tribe_id"],
        device,
        detect_language(request),
        token_id=result["token_id"],
        by_code=True,
    )
    separator = "&" if "?" in redirect_uri else "?"
    # The session accepts only the addresses of the app, see app.auth.login.
    return RedirectResponse(
        url=f"{redirect_uri}{separator}{urlencode({'token': result['token']})}", status_code=303, headers=_NO_STORE
    )


@router.post("/app-login/code", include_in_schema=False, dependencies=[Depends(require_auth_rate_limit)])
def request_new_code(
    request: Request,
    background: BackgroundTasks,
    email: str = Form("", max_length=320),
) -> Any:
    """Send a new code. The answer and its timing are the same for unknown addresses."""
    background.add_task(_request_code, email)
    return _page(request, _form_state(request), code_requested=True)


def _request_code(email: str) -> None:
    from app.database import SessionLocal

    with SessionLocal() as db:
        app_welcome.request_code(db, email)


@router.get("/app-login/disconnect/{token_id}/{proof}", include_in_schema=False)
def disconnect_page(request: Request, token_id: int, proof: str) -> Any:
    """Ask before disconnecting, because mail programs open links on their own."""
    if not member_app_login.is_disconnect_proof(token_id, proof):
        return _page(request, "invalid", 404)
    return _page(request, "disconnect")


@router.post("/app-login/disconnect/{token_id}/{proof}", include_in_schema=False)
def disconnect_phone(request: Request, token_id: int, proof: str, db: Session = Depends(get_db)) -> Any:
    """Sign the phone out that the mail was about."""
    if not member_app_login.is_disconnect_proof(token_id, proof):
        return _page(request, "invalid", 404)
    member_app_login.disconnect_by_mail(db, token_id, get_client_ip(request))
    return _page(request, "disconnected")
