"""Admin area landing page and document statistics."""

import logging
from typing import Annotated

from fastapi import Depends, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import get_admin_user
from app.utils.document_statistics import document_statistics
from app.views.base import APIRouter, get_db, require_login, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/admin", include_in_schema=False)
@require_login
async def admin_home(request: Request):
    """Render the admin landing page with all admin pages grouped by topic."""
    if get_admin_user(request) is None:
        logger.warning("Non-admin user attempted to access /admin")
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    return templates.TemplateResponse(
        "admin/overview.html",
        {
            "request": request,
            "app_version": settings.version,
            "build_date": getattr(settings, "build_date", None),
            "git_sha": (getattr(settings, "git_sha", "") or "")[:7],
        },
    )


@router.get("/admin/statistics", include_in_schema=False)
@require_login
async def admin_statistics(
    request: Request,
    admin: Annotated[dict | None, Depends(get_admin_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    """Show aggregate counts for documents visible to this administrator."""
    if admin is None:
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    stats = await run_in_threadpool(document_statistics, db, request)
    return templates.TemplateResponse(
        "admin/statistics.html",
        {"request": request, "stats": stats},
        headers={"Cache-Control": "private, no-store"},
    )
