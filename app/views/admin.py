"""Admin area landing page and document statistics."""

import logging
from typing import Annotated

from fastapi import Depends, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import get_admin_user
from app.utils.document_statistics import document_statistics
from app.utils.feature_usage import feature_overview
from app.utils.tribe_usage import SORT_KEYS, monthly_overview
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
    features = await run_in_threadpool(feature_overview, db)
    return templates.TemplateResponse(
        "admin/statistics.html",
        {"request": request, "stats": stats, "features": features},
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/admin/usage", include_in_schema=False)
@require_login
async def admin_usage(
    request: Request,
    admin: Annotated[dict | None, Depends(get_admin_user)],
    db: Annotated[Session, Depends(get_db)],
    month: str = "this",
    sort: str = "cost",
    order: str = "desc",
) -> Response:
    """Show usage, estimated cost and revenue per Tribe for this or last month (#1506)."""
    if admin is None:
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

    month = "last" if month == "last" else "this"
    order = "asc" if order == "asc" else "desc"
    sort = sort if sort in SORT_KEYS else "cost"
    rows = await run_in_threadpool(monthly_overview, db, int(month == "last"), sort, order == "desc")
    return templates.TemplateResponse(
        "admin/usage.html",
        {"request": request, "rows": rows, "month": month, "sort": sort, "order": order, "columns": SORT_KEYS},
        headers={"Cache-Control": "private, no-store"},
    )
