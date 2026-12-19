"""
General routes for the application homepage and basic pages.
"""

import hashlib
from datetime import date, datetime, time, timezone
from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import case, func
from sqlalchemy.orm import Query, Session

from app.utils.cache import cache_get, cache_set
from app.utils.config_validator import get_provider_status, validate_storage_configs
from app.utils.user_scope import get_current_owner_id
from app.views.account_nav import billing_configured as is_billing_configured
from app.views.base import APIRouter, get_db, logger, require_login, templates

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

    integration_counts = _integration_counts()

    from app.auth import get_admin_user
    from app.config import settings
    from app.models import FileRecord, UserProfile
    from app.utils.start_page import build_start_page, empty_start_page, own_files

    today = datetime.now(timezone.utc).date()

    # Admin status goes through get_current_user() so a revoked session cannot
    # keep seeing instance-wide numbers.
    is_admin = get_admin_user(request) is not None
    owner_id = get_current_owner_id(request)
    day_start = datetime.combine(today, time.min, tzinfo=timezone.utc)
    month_start = day_start.replace(day=1)

    def _file_counts(base: Query) -> dict[str, int]:
        """Count the files of *base* in total, today and this month with one query."""
        total, files_today, files_month = base.with_entities(
            func.count(FileRecord.id),
            func.sum(case((FileRecord.created_at >= day_start, 1), else_=0)),
            func.sum(case((FileRecord.created_at >= month_start, 1), else_=0)),
        ).one()
        return {
            "processed_files": int(total or 0),
            "files_today": int(files_today or 0),
            "files_month": int(files_month or 0),
        }

    empty_counts = {"processed_files": 0, "files_today": 0, "files_month": 0}
    platform_stats: dict[str, int] | None = None
    start_page = empty_start_page()
    # True when the start page data could not be read. The template then shows an
    # error with a retry link instead of "nothing waiting" and zero counts.
    start_page_error = False
    profile: UserProfile | None = None
    try:
        # Everything a signed-in user sees covers only their own documents.
        # In single-user mode the owner filters are no-ops.
        own_counts = _file_counts(own_files(db.query(FileRecord.id), request, owner_id))
        if owner_id:
            profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
        start_page = build_start_page(
            db,
            request,
            owner_id,
            profile,
            document_count=own_counts["processed_files"],
            system_destinations=integration_counts["storage_targets"],
        )

        # Instance-wide numbers are for administrators only, and only as one
        # line that leads to the admin overview.
        if is_admin and settings.multi_user_enabled:
            platform_stats = {
                "processed_files": db.query(func.count(FileRecord.id)).scalar() or 0,
                "unique_users": db.query(func.count(func.distinct(FileRecord.owner_id)))
                .filter(FileRecord.owner_id.isnot(None))
                .scalar()
                or 0,
            }
    except Exception as e:
        logger.error(f"Error computing start page data: {e}")
        own_counts = dict(empty_counts)
        start_page = empty_start_page()
        platform_stats = None
        start_page_error = True

    # Plan and limits are shown only where billing is configured; an instance
    # without billing has nothing to upgrade to.
    billing_configured = is_billing_configured()
    user_usage = None
    user_tier = None
    can_upgrade = False
    if billing_configured and owner_id:
        try:
            from app.utils.subscription import TIER_ORDER, get_tier, get_user_usage

            user_tier = get_tier((profile.subscription_tier if profile else None) or "free", db)
            user_usage = get_user_usage(db, owner_id)
            can_upgrade = user_tier.get("id") != TIER_ORDER[-1]
        except Exception as e:
            logger.error(f"Error fetching subscription info: {e}")
            user_tier = None
            user_usage = None

    stats = {**own_counts, **integration_counts}

    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "stats": stats,
            "platform_stats": platform_stats,
            "attention": start_page["attention"],
            "upcoming_count": start_page.get("upcoming", 0),
            # Tax season link (#1530): January to July, last year's folder.  No query, just the date.
            "tax_link_year": date.today().year - 1 if date.today().month <= 7 else None,
            "recent_documents": start_page["recent"],
            "checklist": start_page["checklist"],
            "start_page_error": start_page_error,
            "billing_configured": billing_configured,
            "user_usage": user_usage,
            "user_tier": user_tier,
            "can_upgrade": can_upgrade,
            "multi_user_enabled": settings.multi_user_enabled,
            "is_admin": is_admin,
            "allow_signup": settings.multi_user_enabled and settings.allow_local_signup,
        },
    )


@router.get("/about", include_in_schema=False)
async def serve_about(request: Request):
    """Serve the about page."""
    return templates.TemplateResponse("about.html", {"request": request})


@router.get("/privacy", include_in_schema=False)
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


@router.get("/support", include_in_schema=False)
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

    signed_in = bool(get_current_user(request))
    return templates.TemplateResponse(
        "account/delete.html" if signed_in else "account_delete.html",
        {"request": request, "csrf_token": getattr(request.state, "csrf_token", ""), "signed_in": signed_in},
    )


@router.get("/imprint", include_in_schema=False)
async def serve_imprint(request: Request):
    """Serve the imprint/impressum page."""
    return templates.TemplateResponse("imprint.html", {"request": request})


@router.get("/upload", include_in_schema=False)
@require_login
async def serve_upload(request: Request):
    """Serve the upload page."""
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


@router.get("/terms", include_in_schema=False)
async def serve_terms(request: Request):
    """Serve the terms of service page."""
    current_date = date.today().strftime(_DATE_DISPLAY_FORMAT)
    return templates.TemplateResponse("terms.html", {"request": request, "current_date": current_date})
