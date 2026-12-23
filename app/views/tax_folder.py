"""Tax folder pages and the public download for the tax adviser (#1530)."""

import datetime as dt
import re

from fastapi import Depends, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.utils.features import require_feature
from app.utils.tax_folder import download_name, export_for_token
from app.views import next_tax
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
def tax_page(
    request: Request, year: int, person: str | None = Query(default=None, max_length=255), db: Session = Depends(get_db)
) -> Response:
    """Render the year; in the classic interface a shell whose data comes from ``/api/tax-folder``."""
    page = next_tax.tax_page(request, db, year, person)
    if page is not None:
        return page
    return templates.TemplateResponse("tax_folder.html", {"request": request, "year": year})


@router.get("/binder", include_in_schema=False)
@require_login
def binder_page(request: Request, year: int | None = None) -> HTMLResponse:
    """Year binder to print (#1619); data comes from ``/api/binders``."""
    chosen = year if year and 1990 <= year <= 2100 else dt.date.today().year - 1
    return templates.TemplateResponse("binder.html", {"request": request, "year": chosen})


@router.get("/properties/{code}/{year}", include_in_schema=False)
@require_login
def property_year_page(request: Request, code: str, year: int, db: Session = Depends(get_db)) -> HTMLResponse:
    """Property year file (#1621); data comes from ``/api/properties``.  Another person's property is a 404."""
    from app.utils.property_year import property_by_code
    from app.utils.user_scope import get_current_owner_id

    if not re.fullmatch(r"[0-9a-f]{6}", code) or not 1990 <= year <= 2100:
        return HTMLResponse(status_code=404)
    prop = property_by_code(db, get_current_owner_id(request) or "default", code)
    if prop is None:
        return HTMLResponse(status_code=404)
    return templates.TemplateResponse(
        "property_year.html", {"request": request, "code": code, "year": year, "property_name": prop["name"]}
    )


@router.get("/receipts", include_in_schema=False)
@require_login
def receipts_home(request: Request) -> RedirectResponse:
    """Open the session of last month, the one a session at the start of a month is about (#1620)."""
    from app.utils.receipt_session import previous_month

    return RedirectResponse(url=f"/receipts/{previous_month(dt.date.today())}", status_code=302)


@router.get("/receipts/{month}", include_in_schema=False)
@require_login
def receipts_page(request: Request, month: str) -> HTMLResponse:
    """Monthly receipts session (#1620); data comes from ``/api/receipt-months``, which scopes to the caller."""
    from app.utils.receipt_session import valid_month

    if not valid_month(month):
        return HTMLResponse(status_code=404)
    return templates.TemplateResponse("receipts_month.html", {"request": request, "month": month})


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
        filename=download_name(export),
        headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/payments", include_in_schema=False)
@require_login
def payments_home(request: Request) -> RedirectResponse:
    """Open the payments of this year, in January of the last one (#1606)."""
    today = dt.date.today()
    return RedirectResponse(url=f"/payments/{today.year - (today.month == 1)}", status_code=302)


@router.get("/payments/{year}", include_in_schema=False)
@require_login
def payments_page(request: Request, year: int) -> HTMLResponse:
    """Payments and their receipts (#1606, #1618); data comes from ``/api/payments``, limited to the caller."""
    if not 1990 <= year <= 2100:
        return HTMLResponse(status_code=404)
    return templates.TemplateResponse("payments.html", {"request": request, "year": year})
