"""Entry point of the account area and redirects from the former addresses of its sections.

The sections themselves are served by their own view modules (profile, privacy
rules, tribes, devices, API tokens, shared links, subscription, account
deletion); the list of sections is in :mod:`app.views.account_nav`.
"""

from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.utils.separator_codes import DEFAULT_SHEETS, MAX_SHEETS, MIN_SHEETS
from app.views.account_nav import ACCOUNT_HOME_PATH, MOVED_ACCOUNT_PAGES
from app.views.base import APIRouter, redirect_to_moved_page, require_login, templates

router = APIRouter()

ACCOUNT_START_PATH = "/account/profile"


@router.get(ACCOUNT_HOME_PATH, include_in_schema=False)
@require_login
async def account_home(request: Request) -> RedirectResponse:
    """Open the account area on its first section."""
    return RedirectResponse(url=ACCOUNT_START_PATH, status_code=302)


@router.get("/account/pdf-passwords", include_in_schema=False)
@require_login
async def pdf_passwords_page(request: Request) -> HTMLResponse:
    """Render the account frame. Only the authenticated API supplies the saved labels."""
    return templates.TemplateResponse("account/pdf_passwords.html", {"request": request})


@router.get("/account/sftp", include_in_schema=False, response_model=None)
@require_login
async def sftp_intake_page(request: Request) -> HTMLResponse | RedirectResponse:
    """Render the scanner upload (SFTP) page. Login details come from the authenticated API."""
    from app.config import settings

    if not settings.sftp_intake_enabled:
        return RedirectResponse(url=ACCOUNT_START_PATH, status_code=302)
    return templates.TemplateResponse("account/sftp.html", {"request": request})


@router.get("/account/mail-address", include_in_schema=False, response_model=None)
@require_login
async def mail_address_page(request: Request) -> HTMLResponse | RedirectResponse:
    """Render the page for the own mail address (#1557). The data comes from the authenticated API."""
    from app.views.account_nav import mail_address_available

    if not mail_address_available():
        return RedirectResponse(url=ACCOUNT_START_PATH, status_code=302)
    return templates.TemplateResponse("account/mail_address.html", {"request": request})


@router.get("/account/separator-sheets", include_in_schema=False)
@require_login
async def separator_sheets_page(request: Request) -> HTMLResponse:
    """Render the page that prints separator sheets with a QR code, optionally for a person."""
    from starlette.concurrency import run_in_threadpool

    from app.api.separator_sheets import recipient_choices
    from app.database import SessionLocal
    from app.utils.user_scope import get_current_owner_id

    def _choices() -> list[dict]:
        with SessionLocal() as db:
            return recipient_choices(db, get_current_owner_id(request))

    return templates.TemplateResponse(
        "account/separator_sheets.html",
        {
            "request": request,
            "min_sheets": MIN_SHEETS,
            "max_sheets": MAX_SHEETS,
            "default_sheets": DEFAULT_SHEETS,
            "recipients": await run_in_threadpool(_choices),
        },
    )


@router.get("/account/places", include_in_schema=False)
@require_login
async def places_page(request: Request) -> HTMLResponse:
    """Render "Where your documents are": the person's own destinations in plain words (#1598)."""
    from starlette.concurrency import run_in_threadpool

    from app.database import SessionLocal
    from app.services.document_places import places_for
    from app.services.folder_structure import fixed_years
    from app.utils.user_scope import get_current_owner_id

    def _context() -> dict[str, Any]:
        with SessionLocal() as db:
            owner_id = get_current_owner_id(request)
            return {"places": places_for(db, owner_id), "fixed_years": fixed_years(db, owner_id, date.today())}

    return templates.TemplateResponse("account/places.html", {"request": request, **await run_in_threadpool(_context)})


@router.get("/account/notifications", include_in_schema=False)
@require_login
def notifications_page(request: Request) -> HTMLResponse:
    """Render when and how the person hears about open questions (#1587)."""
    from app.config import settings
    from app.database import SessionLocal
    from app.utils.notification_plan import mail_address, plan_of
    from app.utils.user_scope import get_current_owner_id

    owner_id = get_current_owner_id(request)
    with SessionLocal() as db:
        plan = plan_of(db, owner_id) if owner_id else None
        context = {
            "plan": plan,
            "address": mail_address(db, owner_id) if owner_id else None,
            "mail_ready": bool(settings.email_host),
            "time_zone": settings.reminder_time_zone,
        }
        return templates.TemplateResponse("account/notifications.html", {"request": request, **context})


def _moved_page_handler(new_path: str) -> Callable[[Request], Awaitable[RedirectResponse]]:
    """Return a route handler that redirects permanently to *new_path*."""

    async def moved_page(request: Request) -> RedirectResponse:
        return redirect_to_moved_page(request, new_path)

    return moved_page


for _old_path, _new_path in MOVED_ACCOUNT_PAGES.items():
    router.add_api_route(
        _old_path,
        _moved_page_handler(_new_path),
        methods=["GET"],
        include_in_schema=False,
        name=f"moved_account_page{_old_path.replace('/', '_').replace('-', '_')}",
    )
