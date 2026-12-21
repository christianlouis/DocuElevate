"""Tax folder pages and the public download for the tax adviser (#1530)."""

import datetime as dt

from fastapi import Depends, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.utils.features import require_feature
from app.utils.tax_folder import export_for_token
from app.views.base import APIRouter, require_login, templates
from app.views.calendar_feed import _limited

router = APIRouter()


@router.get("/tax", include_in_schema=False, dependencies=[Depends(require_feature("tax_and_deadlines"))])
@require_login
def tax_home(request: Request) -> RedirectResponse:
    """Open the folder of the last year."""
    return RedirectResponse(url=f"/tax/{dt.date.today().year - 1}", status_code=302)


@router.get("/tax/{year}", include_in_schema=False, dependencies=[Depends(require_feature("tax_and_deadlines"))])
@require_login
def tax_page(request: Request, year: int) -> HTMLResponse:
    """Render the shell; data comes from ``/api/tax-folder``."""
    return templates.TemplateResponse("tax_folder.html", {"request": request, "year": year})


@router.get("/binder", include_in_schema=False)
@require_login
def binder_page(request: Request, year: int | None = None) -> HTMLResponse:
    """Year binder to print (#1619); data comes from ``/api/binders``."""
    chosen = year if year and 1990 <= year <= 2100 else dt.date.today().year - 1
    return templates.TemplateResponse("binder.html", {"request": request, "year": chosen})


@router.get("/tax-export/{token}", include_in_schema=False)
def tax_download(token: str, request: Request, db: Session = Depends(get_db)) -> Response:
    """Download for the tax adviser.  The secret in the URL is the only authentication; every failure is a 404."""
    client = request.client.host if request.client else "unknown"
    if _limited(f"tax:{client}"):
        return Response(status_code=429, headers={"Retry-After": "3600"})
    export = export_for_token(db, token)
    if export is None or not export.file_path:
        return Response(status_code=404)
    return FileResponse(
        export.file_path,
        media_type="application/zip",
        filename=f"Steuermappe-{export.tax_year}.zip",
        headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
    )
