"""Consent page of the remote MCP server and the list of connected assistants (#1560)."""

import logging
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.auth import get_current_user
from app.mcp_remote import connector_url, remote_mcp_enabled
from app.services.mcp_oauth import (
    CONSENT_PATH,
    EXTRAS,
    KNOWN_HOSTS,
    SCOPE_FULLTEXT,
    SCOPE_SENSITIVE,
    SCOPE_TAX,
    active_grants,
    create_grant,
    is_loopback,
    read_consent_request,
    redirect_with,
    revoke_grant,
)
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, Depends, HTTPException, Session, get_db, require_login, templates

logger = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

ASSISTANTS_PATH = "/account/assistants"
_NO_STORE = {
    "Cache-Control": "no-store",
    # Nobody may show this page inside their own and collect the click.
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
}


def _require_enabled() -> None:
    if not remote_mcp_enabled():
        raise HTTPException(status_code=404)


def _browser_owner(request: Request) -> str | None:
    """Return the owner id of a person signed in with a browser session. API tokens must not give consent."""
    if getattr(request.state, "api_token_user", None) or request.headers.get("authorization"):
        return None
    if get_current_user(request) is None:
        return None
    return get_current_owner_id(request)


def _page(request: Request, status_code: int = 200, **context: object) -> Response:
    return templates.TemplateResponse(
        "oauth_consent.html", {"request": request, **context}, status_code=status_code, headers=_NO_STORE
    )


@router.get(CONSENT_PATH, response_class=HTMLResponse, dependencies=[Depends(_require_enabled)])
def consent_page(request: Request, value: Annotated[str, Query(alias="request", max_length=8000)] = "") -> Response:
    """Ask the signed-in user whether the assistant may read their documents."""
    consent = read_consent_request(value)
    if consent is None:
        return _page(request, 400, consent=None)
    if _browser_owner(request) is None:
        request.session["redirect_after_login"] = f"{CONSENT_PATH}?{request.url.query}"
        return RedirectResponse("/login", status_code=302, headers={"Cache-Control": "no-store"})
    return _consent_form(request, consent, value)


def _consent_form(request: Request, consent: dict, value: str, *, missing_choice: bool = False) -> Response:
    uri = consent["redirect_uri"]
    host = urlsplit(uri).hostname or ""
    user = get_current_user(request) or {}
    requested = consent.get("scopes")
    return _page(
        request,
        400 if missing_choice else 200,
        consent=consent,
        consent_value=value,
        # A known host decides the name; what an app calls itself proves nothing.
        app_name=KNOWN_HOSTS.get(host) or consent.get("client_name") or host,
        host=host,
        known=host in KNOWN_HOSTS,
        local_app=is_loopback(uri),
        account=user.get("email") or user.get("preferred_username") or user.get("name"),
        offers_full_text=not requested or SCOPE_FULLTEXT in requested,
        offers_sensitive=not requested or {SCOPE_FULLTEXT, SCOPE_SENSITIVE} <= set(requested),
        offers_tax=not requested or SCOPE_TAX in requested,
        offered_extras=[key for key, scopes in EXTRAS.items() if not requested or set(scopes) & set(requested)],
        missing_choice=missing_choice,
    )


@router.post(CONSENT_PATH, dependencies=[Depends(_require_enabled)])
def consent_decision(
    request: Request,
    value: Annotated[str, Form(alias="request", max_length=8000)],
    decision: Annotated[Literal["allow", "deny"], Form()],
    access: Annotated[Literal["overview", "full", "sensitive"] | None, Form()] = None,
    extra: Annotated[
        list[Literal["ask", "tasks", "profile", "payments", "letters", "letters_send"]] | None, Form()
    ] = None,
    db: Session = Depends(get_db),
) -> Response:
    """Store the decision and send the browser back to the assistant."""
    consent = read_consent_request(value)
    if consent is None:
        return _page(request, 400, consent=None)
    owner_id = _browser_owner(request)
    if owner_id is None:
        raise HTTPException(status_code=401, detail="Sign in to decide")
    if decision == "deny":
        target = redirect_with(consent["redirect_uri"], error="access_denied", state=consent.get("state"))
    elif access is None:
        return _consent_form(request, consent, value, missing_choice=True)
    else:
        target = create_grant(
            db, owner_id, consent, full_text=access != "overview", sensitive=access == "sensitive", extras=extra or ()
        )
    return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})


@router.get(ASSISTANTS_PATH, response_class=HTMLResponse, dependencies=[Depends(_require_enabled)])
@require_login
def assistants_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show how to connect an assistant and which ones are connected."""
    owner_id = get_current_owner_id(request)
    return templates.TemplateResponse(
        "account/assistants.html",
        {
            "request": request,
            "connector_url": connector_url(),
            "grants": active_grants(db, owner_id) if owner_id else [],
            "csrf_token": getattr(request.state, "csrf_token", ""),
        },
    )


@router.post(ASSISTANTS_PATH + "/{grant_id}/revoke", dependencies=[Depends(_require_enabled)])
@require_login
def disconnect_assistant(request: Request, grant_id: int, db: Session = Depends(get_db)) -> Response:
    """End a connection. Its tokens stop working at once."""
    owner_id = get_current_owner_id(request)
    if not owner_id or not revoke_grant(db, owner_id, grant_id):
        raise HTTPException(status_code=404, detail="Connection not found")
    return RedirectResponse(ASSISTANTS_PATH, status_code=303)
