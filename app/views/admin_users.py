"""Admin view: user management dashboard."""

import logging

from fastapi import Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import get_admin_user
from app.views.base import APIRouter, get_db, require_login, settings, templates  # noqa: F401

logger = logging.getLogger(__name__)
router = APIRouter()


def _require_admin(request: Request) -> dict | None:
    """Return the current user if they are an admin, else ``None`` (the caller redirects)."""
    user = get_admin_user(request)
    if user is None:
        logger.warning("Non-admin user attempted to access /admin/users")
    return user


@router.get("/admin/users")
@require_login
async def admin_users_page(request: Request):
    """Admin user management dashboard — lists all known users."""
    user = _require_admin(request)
    if user is None:
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    try:
        return templates.TemplateResponse(
            "admin_users.html",
            {
                "request": request,
                "app_version": settings.version,
            },
        )
    except Exception as e:
        logger.error(f"Error loading admin users page: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load admin users page",
        )


@router.get("/admin/users/{user_id:path}", include_in_schema=False)
@require_login
async def admin_user_detail_page(request: Request, user_id: str, db: Session = Depends(get_db)):
    """Admin page for one account (#1407): plan, sign-in, counts, integrations, sessions, tokens, audit."""
    from app.utils.admin_account_detail import account_detail

    if _require_admin(request) is None:
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    detail = await run_in_threadpool(account_detail, db, user_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return templates.TemplateResponse(
        "admin/user_detail.html",
        {"request": request, "app_version": settings.version, "account": detail},
    )
