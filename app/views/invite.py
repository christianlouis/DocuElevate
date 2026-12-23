"""Public page of a Tribe invitation (#1594).

``/invite/<token>`` only moves the token into the visitor's session and continues to ``/invite``, so the secret does not
stay in the address bar, the browser history of later pages or the ``Referer`` header.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import auth
from app.models import UserProfile
from app.services import tribe_invitations as invitations
from app.utils.user_scope import _owner_id_from_user
from app.views.base import APIRouter, follow_account, get_db, settings, templates

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _pending(request: Request) -> dict[str, Any]:
    pending = request.session.get(invitations.SESSION_KEY)
    return pending if isinstance(pending, dict) else {}


def _page_state(request: Request, db: Session) -> dict[str, Any]:
    """Return what the page shows. ``invalid`` covers unknown, expired, withdrawn and foreign invitations alike."""
    pending = _pending(request)
    user = auth.get_current_user(request)
    signed_in_as = (user.get("login_email") or user.get("email") or user.get("id")) if user else None
    invalid = {"state": "invalid", "signed_in_as": signed_in_as}
    invitation = invitations.find_open_invitation(db, str(pending.get("token") or ""))
    if invitation is None:
        return invalid
    by_mail = bool(pending.get("by_mail"))
    needs_login = invitations.has_no_login(db, str(invitation.invitee_id))
    inviter = db.query(UserProfile.display_name).filter(UserProfile.user_id == invitation.invited_by).scalar()
    shown = {
        "invitation": invitation,
        "tribe_name": invitations.tribe_name(db, str(invitation.tribe_id)),
        "inviter": inviter or "",
        "signed_in_as": signed_in_as,
    }
    if user:
        addressed = invitations.is_addressed_to(invitation, invitations.identity_values(user))
        # Someone else's account must not take the place of a profile that waits for its own login.
        if addressed or (by_mail and not needs_login):
            return {"state": "accept", **shown}
        return invalid
    if not needs_login:
        return {"state": "sign_in", **shown}
    if not by_mail:
        return {"state": "open_mail", **shown}
    providers = {
        key: auth.SOCIAL_PROVIDERS[key] for key in invitations.CONNECT_PROVIDERS if key in auth.SOCIAL_PROVIDERS
    }
    return {"state": "connect" if providers else "no_provider", "providers": providers, **shown}


def _render(request: Request, db: Session) -> Any:
    context = _page_state(request, db)
    if context["state"] != "invalid":
        follow_account(request, db, str(context["invitation"].invitee_id))
    return templates.TemplateResponse(
        "invite.html",
        {"request": request, "app_version": settings.version, **context},
        status_code=404 if context["state"] == "invalid" else 200,
        headers=_NO_STORE,
    )


@router.get(invitations.INVITE_PATH, include_in_schema=False)
async def invitation_page(request: Request, db: Session = Depends(get_db)) -> Any:
    """Show the invitation the visitor opened, and the one thing to do next."""
    if not settings.auth_enabled:
        return RedirectResponse(url="/", status_code=302)
    return _render(request, db)


@router.get(invitations.INVITE_PATH + "/with/{provider}", include_in_schema=False)
async def connect_with_provider(request: Request, provider: str) -> RedirectResponse:
    """Sign in with a provider and connect that sign-in to the invited profile."""
    pending = _pending(request)
    if provider not in invitations.CONNECT_PROVIDERS or not pending.get("by_mail"):
        return RedirectResponse(url=invitations.INVITE_PATH, status_code=302)
    request.session[invitations.SESSION_KEY] = {**pending, "connect": True}
    return RedirectResponse(url=f"/social-login/{provider}", status_code=302)


@router.get(invitations.INVITE_PATH + "/{token}", include_in_schema=False)
async def open_invitation(request: Request, token: str, m: str = "") -> RedirectResponse:
    """Remember the invitation in the session and continue to the page without the secret."""
    request.session[invitations.SESSION_KEY] = {
        "token": token[:512],
        "by_mail": invitations.is_mail_proof(token, m),
    }
    return RedirectResponse(url=invitations.INVITE_PATH, status_code=303, headers=_NO_STORE)


@router.post(invitations.INVITE_PATH + "/accept", include_in_schema=False)
async def accept_invitation(request: Request, db: Session = Depends(get_db)) -> Any:
    """Accept the opened invitation for the signed-in account."""
    context = _page_state(request, db)
    user = auth.get_current_user(request)
    user_id = _owner_id_from_user(user) if user else None
    if context["state"] != "accept" or not user_id:
        return RedirectResponse(url=invitations.INVITE_PATH, status_code=303)
    invitations.accept(db, context["invitation"], user_id)
    request.session.pop(invitations.SESSION_KEY, None)
    return RedirectResponse(url="/", status_code=303)
