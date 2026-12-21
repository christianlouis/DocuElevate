"""Page to import an existing Paperless-ngx archive (#1708)."""

from fastapi import Request

from app.views.base import APIRouter, require_login, templates

router = APIRouter()

PAPERLESS_IMPORT_PATH = "/setup/paperless-import"


@router.get(PAPERLESS_IMPORT_PATH, include_in_schema=False)
@require_login
def paperless_import_page(request: Request):
    """Render the import page. Connections and progress come from the authenticated API."""
    return templates.TemplateResponse("setup/paperless_import.html", {"request": request})
