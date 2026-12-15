"""
Database configuration wizard view.

Serves the guided UI for configuring a database connection string
and migrating data from one database to another.
"""

import logging

from fastapi import Request
from fastapi.responses import RedirectResponse, Response

from app.auth import get_admin_user
from app.config import settings
from app.utils.config_validator.masking import mask_database_url
from app.views.base import APIRouter, templates

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/database-wizard")
async def database_wizard(request: Request) -> Response:
    """Render the database configuration wizard page (administrators only).

    The page shows the masked database URL (host, database and user name), so
    it must not be served to anonymous visitors.  Auth-free single-user
    installs have no accounts and keep working.
    """
    if settings.auth_enabled and get_admin_user(request) is None:
        logger.warning("Non-admin visitor attempted to access /database-wizard")
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(
        "db_wizard.html",
        {
            "request": request,
            "current_database_url": mask_database_url(settings.database_url),
        },
    )
