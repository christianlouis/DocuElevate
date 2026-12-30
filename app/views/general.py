"""
General routes for the application homepage and basic pages.
"""

import hashlib
from datetime import date
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.utils.cache import cache_get, cache_set
from app.utils.config_validator import get_provider_status, validate_storage_configs
from app.utils.features import home_mode, require_feature, require_hosted_service, require_legal_pages
from app.utils.ui_interface import CLASSIC, RESCUE_COOKIE, RESCUE_COOKIE_SECONDS
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, logger, require_login, templates
from app.views.next_start import next_start_page
from app.views.public_start import FIRST_MONTH_URL, build_public_start

router = APIRouter()

# Date format constant
_DATE_DISPLAY_FORMAT = "%B %d, %Y"


def _integration_counts() -> dict[str, int]:
    """Cache only the two instance-wide totals, keeping provider details out of Redis."""
    key = "start:integrations"
    counts = cache_get(key)
    if counts is None:
        providers = get_provider_status()
        targets = validate_storage_configs()
        storage = {"dropbox", "nextcloud", "sftp", "s3", "ftp", "webdav", "google_drive", "onedrive"}
        counts = {
            "active_integrations": sum(1 for provider in providers.values() if provider["configured"]),
            "storage_targets": sum(1 for name, issues in targets.items() if not issues and name in storage),
        }
        cache_set(key, counts, ttl=60)
    return counts


@router.get("/", include_in_schema=False)
async def serve_index(request: Request, db: Session = Depends(get_db)):
    """
    Serve the index/home page.

    If the system requires initial setup, redirect to the setup wizard.
    """
    # Check if setup wizard is needed
    from app.utils.settings_service import get_setting_from_db
    from app.utils.setup_wizard import is_setup_required

    # Setup may be completed by either the browser wizard or the declarative
    # agentic flow.  Both are server-owned DB markers.
    setup_skipped = get_setting_from_db(db, "_setup_wizard_skipped")
    setup_completed = get_setting_from_db(db, "_setup_wizard_completed")

    # Setup state is server-owned. A query parameter must never be able to
    # bypass an incomplete first-run configuration.
    if not setup_skipped and not setup_completed and is_setup_required():
        logger.info("System requires initial setup, redirecting to wizard")
        return RedirectResponse(url="/setup?step=1", status_code=303)

    from app.auth import get_admin_user, get_current_user
    from app.config import settings

    # At home there is nothing to advertise: visitors go straight to the sign-in page.
    if home_mode() and settings.auth_enabled and not get_current_user(request):
        return RedirectResponse(url="/login", status_code=302)

    # The new interface (#1751). ``None`` means classic, also when the new page failed.
    if not settings.auth_enabled or get_current_user(request):
        if (page := next_start_page(request, db, _greeting_name(get_current_user(request)))) is not None:
            return page

    # Visitors of a hosted instance read what DocuElevate does before they sign in (#1537).
    if settings.multi_user_enabled and settings.auth_enabled and not get_current_user(request):
        return templates.TemplateResponse(
            "index.html", {"request": request, "is_logged_in": False, "public_start": build_public_start(db)}
        )

    integration_counts = _integration_counts()

    from app.models import FileRecord, UserProfile
    from app.services.bootstrap_admin import needs_own_admin_account
    from app.services.folder_structure import fixed_years
    from app.services.payment_matching import open_suggestions
    from app.services.storage_copies import open_questions
    from app.utils.features import feature_enabled
    from app.utils.start_page import build_start_page, empty_start_page, own_files
    from app.utils.tribe_inbox import pending_inbox_counts
    from app.views.start_tasks import StartContext, build_start_tasks
    from app.views.tribe_manage import routed_tribes

    # Admin status goes through get_current_user() so a revoked session cannot
    # keep the admin card.
    is_admin = get_admin_user(request) is not None
    owner_id = get_current_owner_id(request)
    today = date.today()

    start_page = empty_start_page()
    tribes: list[dict] = []
    # True when the start page data could not be read. The template then shows an
    # error with a retry link above the cards that need no data.
    start_page_error = False
    setup_wizard_open = False
    years = copies = 0
    payments: dict[int, int] = {}
    try:
        setup_wizard_open = home_mode() and needs_own_admin_account(db, get_current_user(request))
        # Everything a signed-in user sees covers only their own documents.
        # In single-user mode the owner filters are no-ops.
        document_count = own_files(db.query(func.count(FileRecord.id)), request, owner_id).scalar() or 0
        profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first() if owner_id else None
        start_page = build_start_page(
            db,
            request,
            owner_id,
            profile,
            document_count=int(document_count),
            system_destinations=integration_counts["storage_targets"],
        )
        if owner_id:
            tribes = routed_tribes(db, owner_id)
            inbox = pending_inbox_counts(db, [tribe["id"] for tribe in tribes])
            tribes = [{**tribe, "inbox": inbox.get(tribe["id"], 0)} for tribe in tribes]
            # Whoever only distributes post has nothing to do there while the inbox is empty.
            tribes = [tribe for tribe in tribes if tribe["is_admin"] or tribe["inbox"]]
            years = len(fixed_years(db, owner_id, today))
            payments = open_suggestions(db, owner_id)
            copies = open_questions(db, owner_id)
    except Exception as e:
        logger.error(f"Error computing start page data: {e}")
        start_page = empty_start_page()
        tribes = []
        start_page_error = True

    attention = start_page["attention"]
    tasks = build_start_tasks(
        StartContext(
            is_admin=is_admin,
            failed=attention["failed"],
            undelivered=attention["delivery_incomplete"],
            review=attention["review_count"],
            paused=attention["paused_count"],
            questions=start_page.get("questions", 0),
            mails=start_page.get("mails", 0),
            emergency=start_page.get("emergency", 0),
            copies_paused=start_page.get("copies_paused", 0),
            payments=payments,
            upcoming=start_page.get("upcoming", 0),
            # Tax season (#1530): January to July, last year's folder.  No query, just the date.
            tax_year=today.year - 1 if today.month <= 7 else None,
            tax_enabled=feature_enabled("tax_and_deadlines"),
            tribes=tribes,
            checklist=start_page["checklist"],
            setup_wizard_open=setup_wizard_open,
            fixed_years=years,
            storage_copies=copies,
        )
    )

    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "greeting_name": _greeting_name(get_current_user(request)),
            "tasks": tasks,
            "checklist": start_page["checklist"],
            "setup_wizard_open": setup_wizard_open,
            "start_page_error": start_page_error,
            "multi_user_enabled": settings.multi_user_enabled,
            "is_admin": is_admin,
        },
    )


def _greeting_name(user: object) -> str:
    """Return the first name for "Hello <name>", or ``""`` when there is no usable name.

    Display only; an email address or a technical id is not shown as a name.
    """
    if not isinstance(user, dict):
        return ""
    for key in ("given_name", "name", "preferred_username"):
        value = str(user.get(key) or "").strip()
        if value and "@" not in value:
            # Some sign-in services send the full name as the given name, too.
            is_full = key == "name" or (key == "given_name" and value == str(user.get("name") or "").strip())
            return value.split()[0] if is_full else value
    return ""


@router.get("/classic", include_in_schema=False)
async def open_classic_interface(request: Request) -> RedirectResponse:
    """Switch this browser to the classic interface for 30 days, or back with ``?off=1`` (#1749).

    The way back for a broken new interface, so it uses no template, script or database, and it always
    goes to the start page: it never takes a target from the request.
    """
    response = RedirectResponse(url="/", status_code=303, headers={"Cache-Control": "no-store"})
    secure = request.url.scheme == "https"
    if request.query_params.get("off") == "1":
        response.delete_cookie(RESCUE_COOKIE, httponly=True, samesite="lax", secure=secure)
    else:
        response.set_cookie(
            RESCUE_COOKIE,
            CLASSIC,
            max_age=RESCUE_COOKIE_SECONDS,
            httponly=True,
            samesite="lax",
            secure=secure,
        )
    return response


@router.get("/about", include_in_schema=False)
async def serve_about(request: Request):
    """Serve the about page."""
    return templates.TemplateResponse("about.html", {"request": request})


@router.get(
    "/self-employed",
    include_in_schema=False,
    dependencies=[Depends(require_hosted_service), Depends(require_feature("tax_and_deadlines"))],
)
async def serve_self_employed(request: Request):
    """Tell self-employed visitors how a box of receipts becomes a sorted folder (#1625)."""
    return templates.TemplateResponse("self_employed.html", {"request": request, "guide_url": FIRST_MONTH_URL})


@router.get("/privacy", include_in_schema=False, dependencies=[Depends(require_legal_pages)])
async def serve_privacy(request: Request):
    """Serve the privacy policy page."""
    return templates.TemplateResponse("privacy.html", {"request": request, "policy_revision": "November 1, 2026"})


@router.get("/data-processors", include_in_schema=False)
async def serve_data_processors(request: Request, db: Session = Depends(get_db)):
    """Show which external services receive user data on this instance, and for what."""
    from app.utils.ai_consent import ai_enabled_for_owner
    from app.utils.data_processors import own_key_entry, own_ocr_entry, processors_for_display
    from app.utils.i18n import detect_language, translate

    owner_id = get_current_owner_id(request)
    owner_ai = ai_enabled_for_owner(owner_id, db=db) if owner_id else None
    locale = detect_language(request)
    own = own_key_entry(owner_id, db=db) if owner_id else None
    own_ocr = own_ocr_entry(owner_id, db=db) if owner_id else None
    processors = processors_for_display(lambda key: translate(key, locale), owner_ai, own, own_ocr)
    return templates.TemplateResponse(
        "data_processors.html",
        {"request": request, "processors": processors, "owner_ai_enabled": owner_ai, "signed_in": bool(owner_id)},
    )


@router.get("/support", include_in_schema=False, dependencies=[Depends(require_hosted_service)])
async def serve_support(request: Request):
    """Serve public support and provider-review information."""
    return templates.TemplateResponse("support.html", {"request": request})


@router.get("/account/delete", include_in_schema=False)
async def serve_account_deletion(request: Request):
    """Serve the deletion entry point with a session-bound CSRF token.

    The page stays public because store listings link to it.  A signed-in user
    sees it as the last section of the account area; a visitor sees the
    standalone page with a link to sign in.  Either way the deletion itself is
    authorised by ``DELETE /api/account``, not by this page.
    """
    from app.auth import get_current_user
    from app.config import settings

    signed_in = bool(get_current_user(request))
    return templates.TemplateResponse(
        "account/delete.html" if signed_in else "account_delete.html",
        {
            "request": request,
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "signed_in": signed_in,
            "payments_on": bool(settings.stripe_secret_key),
        },
    )


@router.get("/imprint", include_in_schema=False, dependencies=[Depends(require_hosted_service)])
async def serve_imprint(request: Request):
    """Serve the imprint/impressum page."""
    return templates.TemplateResponse("imprint.html", {"request": request})


@router.get("/upload", include_in_schema=False)
@require_login
def serve_upload(request: Request, db: Session = Depends(get_db)):
    """Serve the upload page."""
    from app.views.next_add import next_add_page

    if (page := next_add_page(request, db)) is not None:
        return page

    from app.config import settings

    return templates.TemplateResponse(
        "upload.html",
        {
            "request": request,
            "upload_concurrency": settings.upload_concurrency,
            "upload_queue_delay_ms": settings.upload_queue_delay_ms,
            "upload_queue_owner": hashlib.sha256(
                str(get_current_owner_id(request) or "single-user").encode(), usedforsecurity=False
            ).hexdigest(),
            "upload_max_file_size": settings.max_upload_size,
            "upload_enable_deduplication": settings.enable_deduplication,
        },
    )


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    """Serve the favicon."""
    favicon_path = Path(__file__).parent.parent.parent / "frontend" / "static" / "favicon.ico"
    if not favicon_path.exists():
        # If favicon doesn't exist, return a 404
        raise HTTPException(status_code=404, detail="Favicon not found")
    return FileResponse(favicon_path)


@router.get("/license", include_in_schema=False)
async def serve_license(request: Request):
    """Serve the license page."""
    # Try multiple possible locations for the license file
    possible_locations = [
        Path(__file__).parent.parent.parent / "LICENSE",  # Repository root
        Path("/app/LICENSE"),  # Docker container path
        Path.home() / "LICENSE",  # Home directory (fallback)
    ]

    license_text = None

    # Try to read from any of the possible locations
    for path in possible_locations:
        try:
            with open(path, "r") as f:
                license_text = f.read()
                break  # File found and read, exit loop
        except (FileNotFoundError, PermissionError):
            continue  # Try next location

    # If license text is still None, use embedded text
    if license_text is None:
        license_text = """
Apache License
Version 2.0, January 2004
http://www.apache.org/licenses/

This software is licensed under the Apache License 2.0.
The full license text could not be located on this system.
Please visit http://www.apache.org/licenses/LICENSE-2.0 for the complete license text.
"""

    return templates.TemplateResponse("license.html", {"request": request, "license_text": license_text})


@router.get("/cookies", include_in_schema=False)
async def serve_cookies(request: Request):
    """Serve the cookie policy page."""
    current_date = date.today().strftime(_DATE_DISPLAY_FORMAT)
    return templates.TemplateResponse("cookies.html", {"request": request, "current_date": current_date})


@router.get("/terms", include_in_schema=False, dependencies=[Depends(require_legal_pages)])
async def serve_terms(request: Request):
    """Serve the terms of service page."""
    current_date = date.today().strftime(_DATE_DISPLAY_FORMAT)
    return templates.TemplateResponse("terms.html", {"request": request, "current_date": current_date})
