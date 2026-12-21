"""Trash page: documents the user deleted, with restore and delete-now (#1706)."""

from fastapi import Request

from app.utils.trash import retention_days
from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/trash")
@require_login
async def trash_page(request: Request):
    """List the signed-in user's trashed documents; the page loads them from ``GET /api/trash``."""
    return templates.TemplateResponse("trash.html", {"request": request, "retention_days": retention_days()})
