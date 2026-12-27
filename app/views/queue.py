"""Documents in progress: where each one is, and what the operator can do about it."""

from fastapi import Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.utils.document_progress import PHASES, build_progress
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, templates
from app.views.settings import require_admin_access

router = APIRouter()


@router.get("/admin/queue")
@require_login
@require_admin_access
async def queue_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    q: str | None = Query(default=None, max_length=200),
    part: str | None = Query(default=None, max_length=20),
) -> HTMLResponse:
    """Show the administrator's own documents by state; ``part=list`` returns only the list, for the refresh."""
    progress = await run_in_threadpool(build_progress, db, request, get_current_owner_id(request), q)
    return templates.TemplateResponse(
        "admin/queue_list.html" if part == "list" else "queue_dashboard.html",
        {
            "request": request,
            "progress": progress,
            "phases": PHASES,
        },
    )
