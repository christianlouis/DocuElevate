"""View route for the API Tokens management page.

Renders the ``api_tokens.html`` template where users can create, view,
and revoke their personal API tokens for programmatic access.
"""

import logging

from fastapi import APIRouter, Request

from app.utils.token_scopes import AGENT_READ_ONLY, QUESTIONS_ANSWER
from app.views.base import require_login, templates

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/account/api-tokens", include_in_schema=False)
@require_login
async def api_tokens_page(request: Request):
    """Render the API Tokens management page."""
    return templates.TemplateResponse(
        "api_tokens.html",
        {
            "request": request,
            "page_title": "API Tokens",
            "limited_scopes": {"agent": list(AGENT_READ_ONLY), "answers": [QUESTIONS_ANSWER]},
        },
    )
