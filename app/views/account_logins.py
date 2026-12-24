"""Account page "Sign-ins": connect Google and other providers to the own account, and disconnect them."""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app import auth
from app.middleware.audit_log import get_client_ip
from app.services import login_links
from app.services.tribe_invitations import has_own_data
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, templates

router = APIRouter()


def _account(request: Request) -> tuple[dict[str, Any], str] | None:
    """Return the signed-in user and the owner ID, or ``None`` when nothing can be connected here."""
    user = auth.get_current_user(request)
    owner_id = get_current_owner_id(request)
    if not auth.SOCIAL_PROVIDERS or not isinstance(user, dict) or not owner_id:
        return None
    return user, str(owner_id)


@router.get(login_links.LOGINS_PATH, include_in_schema=False, response_model=None)
@require_login
def logins_page(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show the connected sign-ins and what else can be connected."""
    account = _account(request)
    if account is None:
        return RedirectResponse(url="/account/profile", status_code=302)
    user, owner_id = account
    result = request.query_params.get("result")
    own_provider = login_links.own_provider(user)
    return templates.TemplateResponse(
        "account/logins.html",
        {
            "request": request,
            "logins": login_links.connected_logins(db, owner_id),
            "providers": auth.SOCIAL_PROVIDERS,
            "own_provider": own_provider,
            "account_is_empty": own_provider is not None and not has_own_data(db, owner_id),
            "result": result if result in login_links.RESULTS else None,
            "result_is_good": login_links.RESULTS.get(result or "", False),
            "is_admin": bool(user.get("is_admin")),
        },
    )


@router.post(login_links.LOGINS_PATH + "/connect/{provider}", include_in_schema=False, response_model=None)
@require_login
async def connect_login(request: Request, provider: str) -> Response:
    """Send the person to the provider. The callback connects the sign-in to the account that is signed in now."""
    account = await run_in_threadpool(_account, request)
    if account is None or provider not in auth.SOCIAL_PROVIDERS:
        return RedirectResponse(url=login_links.result_url("failed"), status_code=303)
    user, owner_id = account
    if login_links.is_emergency(user):
        return RedirectResponse(url=login_links.result_url("emergency"), status_code=303)
    try:
        response = await auth.start_social_login(request, provider, choose_account=True)
    except Exception:  # noqa: BLE001 - the provider cannot be reached or is set up wrongly
        auth.logger.warning("Could not start connecting a sign-in with %s", provider, exc_info=True)
        response = None
    if response is None:
        return RedirectResponse(url=login_links.result_url("failed"), status_code=303)
    login_links.remember_request(request, provider, owner_id, response.headers["location"])
    # 303: the browser must go on with GET.
    response.status_code = 303
    return response


@router.post(login_links.LOGINS_PATH + "/{login_id}/disconnect", include_in_schema=False, response_model=None)
@require_login
def disconnect_login(request: Request, login_id: int, db: Session = Depends(get_db)) -> Response:
    """Disconnect one of the person's own sign-ins, unless it is the last way in."""
    account = _account(request)
    if account is None:
        return RedirectResponse(url="/account/profile", status_code=303)
    user, owner_id = account
    result, provider = login_links.disconnect(
        db, user, owner_id, login_id, request.session.get("_session_token"), get_client_ip(request)
    )
    task = None
    if provider:
        name = auth.SOCIAL_PROVIDERS.get(provider, {}).get("name", provider.capitalize())
        task = BackgroundTask(
            login_links.notify_changed, user, owner_id, name, connected=False, locale=auth.detect_language(request)
        )
    return RedirectResponse(url=login_links.result_url(result), status_code=303, background=task)
