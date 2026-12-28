"""
Search view for dedicated full-text document search page.

Provides a Google-style search experience with content previews,
powered by Meilisearch via the existing ``/api/search`` backend.
"""

import logging
from typing import Optional
from urllib.parse import urlencode

from fastapi import Query, Request
from fastapi.responses import RedirectResponse

from app.utils.features import feature_availability
from app.utils.trash import retention_days
from app.views.base import APIRouter, require_login, templates

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/search")
@require_login
def search_page(
    request: Request,
    q: Optional[str] = Query(None, max_length=512, description="Full-text search query"),
):
    """Render the dedicated search page.

    The page loads with an empty search box (or pre-filled when *q* is given).
    Actual searching is performed client-side via ``fetch('/api/search')`` so
    that results stream in without a full page reload.
    """
    if not feature_availability().search:
        # Keep bookmarked queries usable through the document list's own search.
        return RedirectResponse("/files?" + urlencode({"search": q}) if q else "/files")
    return templates.TemplateResponse(
        "search.html",
        {
            "trash_days": retention_days(),
            "request": request,
            "query": q or "",
        },
    )
