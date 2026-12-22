"""Account page for bank accounts, cards and payment services (#1629); data from ``/api/financial-accounts``."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.services.bank_connections import enabled as bank_enabled
from app.views.base import APIRouter, require_login, templates

router = APIRouter()


@router.get("/account/financial-accounts", include_in_schema=False)
@require_login
def financial_accounts_page(request: Request) -> HTMLResponse:
    """Render the accounts list."""
    return templates.TemplateResponse(
        "account/financial_accounts.html", {"request": request, "bank_enabled": bank_enabled()}
    )
