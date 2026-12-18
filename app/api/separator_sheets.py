"""Printable separator sheets with a QR code (#1484)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from app.auth import require_login
from app.utils.i18n import DEFAULT_LANGUAGE, detect_language, get_language_info, translate
from app.utils.separator_codes import DEFAULT_SHEETS, MAX_SHEETS, MIN_SHEETS, separator_sheets_pdf

router = APIRouter(tags=["Separator sheets"])


def _locale(request: Request) -> str:
    language = get_language_info(detect_language(request))
    return language["code"] if language else DEFAULT_LANGUAGE


@router.get(
    "/separator-sheets.pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "Printable separator sheets"}},
)
@require_login
async def separator_sheets(
    request: Request,
    count: Annotated[int, Query(ge=MIN_SHEETS, le=MAX_SHEETS)] = DEFAULT_SHEETS,
) -> Response:
    """Return a PDF with *count* separator sheets, one per page, each with its own QR code.

    The codes carry no personal data, so the sheets work for every account.
    """
    footer = translate("separator_sheets.sheet_footer", _locale(request))
    pdf = await run_in_threadpool(separator_sheets_pdf, count, footer=footer)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="trennblaetter.pdf"',
            "Cache-Control": "no-store",
        },
    )
