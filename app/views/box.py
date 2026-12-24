"""Connect a person's own Box account through the app the operator registered at Box."""

import json
import logging
import secrets
from urllib.parse import urlencode

from fastapi import Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.models import IntegrationType, UserIntegration
from app.services.trial_journey import after_sign_in, switch_on_after_sign_in
from app.utils.borrowed_credentials import is_borrowed_for
from app.utils.box_client import TOKEN_URL, box_configured, grant_from_answer
from app.utils.destination_health import REASON_AUTH
from app.utils.encryption import encrypt_value
from app.utils.oauth_helper import exchange_oauth_token
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, Depends, get_db, require_login, settings
from app.views.storage_sign_in import failed_page, refused_reason

router = APIRouter()
logger = logging.getLogger(__name__)

_AUTHORIZE_URL = "https://account.box.com/api/oauth2/authorize"
_SESSION_KEY = "box_oauth"


def _redirect_uri() -> str:
    """Return the address registered at Box. It never comes from the Host header of the request."""
    base = settings.public_base_url or f"https://{settings.external_hostname or 'localhost'}"
    return f"{base.rstrip('/')}/box-callback"


def _own_connection(db: Session, integration_id: int | None, owner_id: str | None) -> UserIntegration | None:
    if integration_id is None or not owner_id:
        return None
    return (
        db.query(UserIntegration)
        .filter(
            UserIntegration.id == integration_id,
            UserIntegration.owner_id == owner_id,
            UserIntegration.integration_type == IntegrationType.BOX,
        )
        .first()
    )


@router.get("/box-setup")
@require_login
async def box_sign_in(
    request: Request, integration_id: int | None = Query(None), db: Session = Depends(get_db)
) -> Response:
    """Go to the sign-in at Box for one of the person's own connections."""
    owner_id = get_current_owner_id(request)
    integration = _own_connection(db, integration_id, owner_id)
    if integration is None:
        return failed_page(request, db, "Box", "gone", status_code=404)
    if is_borrowed_for(db, integration, owner_id):
        return failed_page(request, db, "Box", "borrowed", integration_id=integration_id, status_code=403)
    if not box_configured():
        return failed_page(request, db, "Box", "not_set_up", integration_id=integration_id, status_code=503)
    state, redirect_uri = secrets.token_urlsafe(32), _redirect_uri()
    request.session[_SESSION_KEY] = {"integration_id": integration.id, "state": state, "redirect_uri": redirect_uri}
    query = {
        "client_id": settings.box_client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": "root_readwrite",
        "state": state,
    }
    return RedirectResponse(url=f"{_AUTHORIZE_URL}?{urlencode(query)}", status_code=303)


@router.get("/box-callback")
@require_login
async def box_callback(
    request: Request,
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
    db: Session = Depends(get_db),
) -> Response:
    """Take the code from Box, exchange it on the server and store the sign-in with the connection."""
    # Each sign-in can be finished once.
    pending = request.session.pop(_SESSION_KEY, None) or {}
    integration_id = pending.get("integration_id")

    def failed(reason: str, status_code: int = 200) -> Response:
        return failed_page(request, db, "Box", reason, integration_id=integration_id, status_code=status_code)

    if error or not code:
        return failed(refused_reason(error or ""))
    if not state or not pending.get("state") or not secrets.compare_digest(state, pending["state"]):
        return failed("expired", 400)
    owner_id = get_current_owner_id(request)
    integration = _own_connection(db, integration_id, owner_id)
    if integration is None:
        return failed("gone", 404)
    if is_borrowed_for(db, integration, owner_id):
        return failed("borrowed", 403)
    try:
        answer = await run_in_threadpool(
            exchange_oauth_token,
            provider_name="Box",
            token_url=TOKEN_URL,
            payload={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.box_client_id or "",
                "client_secret": settings.box_client_secret or "",
                "redirect_uri": pending["redirect_uri"],
            },
        )
        paused_for_sign_in = integration.paused_reason == REASON_AUTH
        switch_on_after_sign_in(integration)
        integration.credentials = encrypt_value(json.dumps(grant_from_answer(answer)))
        integration.last_error = None
        db.commit()
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the person gets the same page
        db.rollback()
        logger.warning("Box sign-in of integration %s failed: %s", integration_id, type(exc).__name__)
        return failed("failed", 502)
    logger.info("Box sign-in saved for integration %s", integration.id)
    if paused_for_sign_in:
        # The new sign-in removes the cause: send what waited (#1346).
        from app.tasks.upload_to_user_integration import _resume_after_probe

        _resume_after_probe(int(integration.id), str(integration.integration_type), str(integration.name))
    return RedirectResponse(url=after_sign_in(db, owner_id, int(integration.id)), status_code=303)
