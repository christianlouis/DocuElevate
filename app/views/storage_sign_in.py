"""What people see after signing in at Dropbox, Google Drive, OneDrive or Box: one page while it is saved, one when it failed."""

from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.services.trial_journey import after_sign_in, way_back
from app.utils.user_scope import get_current_owner_id
from app.views.base import templates

SETUP_PAGES = {
    "Dropbox": "/dropbox-setup",
    "Google Drive": "/google-drive-setup",
    "OneDrive": "/onedrive-setup",
    "Box": "/box-setup",
}
#: Trying again does not help with these.
_FINAL_REASONS = ("gone", "borrowed", "not_set_up")


def _back_url(request: Request, db: Session, provider: str, integration_id: int | None, reason: str = "") -> str:
    """Return where to try again: the first setup while it is open, else the page of this storage."""
    if provider == "Box" and (integration_id is None or reason in _FINAL_REASONS):
        # Box has no page of its own; its address leads straight to the sign-in.
        return way_back(db, get_current_owner_id(request))
    if integration_id is None:
        return SETUP_PAGES[provider]
    back = way_back(db, get_current_owner_id(request))
    return back if back == "/onboarding" else f"{SETUP_PAGES[provider]}?{urlencode({'integration_id': integration_id})}"


def failed_page(
    request: Request,
    db: Session,
    provider: str,
    reason: str = "failed",
    *,
    integration_id: int | None = None,
    status_code: int = 200,
) -> Response:
    """Say in the person's language that the storage was not connected.

    Args:
        request: The current request.
        db: Active database session.
        provider: Name of the storage, a key of :data:`SETUP_PAGES`.
        reason: Suffix of a ``storage_sign_in.reason_…`` translation.
        integration_id: The person's own connection, ``None`` for the one of the operator.
        status_code: HTTP status of the page.
    """
    context = {
        "request": request,
        "provider": provider,
        "reason": reason,
        "back_url": _back_url(request, db, provider, integration_id, reason),
    }
    return templates.TemplateResponse("storage_sign_in_failed.html", context, status_code=status_code)


def refused_reason(error: str) -> str:
    """Return the reason for the ``error`` a provider sent back. Its text is never shown."""
    return "cancelled" if error == "access_denied" else "failed"


def finishing_page(
    request: Request, db: Session, provider: str, exchange_url: str, fields: dict[str, Any], integration_id: int | None
) -> Response:
    """Show the page that sends the code to *exchange_url* once and then goes on."""
    context = {
        "request": request,
        "provider": provider,
        "exchange_url": exchange_url,
        "fields": {key: value for key, value in fields.items() if value is not None},
        "integration_id": integration_id,
        "next_url": after_sign_in(db, get_current_owner_id(request), integration_id)
        if integration_id is not None
        else "/admin/status",
        "back_url": _back_url(request, db, provider, integration_id),
    }
    return templates.TemplateResponse("storage_sign_in.html", context)
