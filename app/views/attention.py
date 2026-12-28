"""Work lists for the signed-in user's documents."""

from fastapi import Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.api.review_queue import ReviewGroup, ReviewSort, review_items
from app.config import settings
from app.utils.agent_questions import open_questions
from app.utils.attention import build_delivery_list, build_failed_list
from app.utils.attention_items import later_options
from app.utils.i18n import detect_language
from app.utils.stuck_documents import reason_texts
from app.utils.user_scope import get_current_owner_id
from app.views import next_failed
from app.views.base import APIRouter, get_db, require_login, templates
from app.views.decisions import CARDS_PATH, decisions_context
from app.views.next_ask import ASK_PATH, next_ask_page

router = APIRouter()


@router.get(ASK_PATH, include_in_schema=False)
@require_login
def letter_questions(request: Request, db: Session = Depends(get_db)) -> Response:
    """Ask one question after the other next to the letter; the classic interface has its own lists instead."""
    page = next_ask_page(request, db)
    return page if page is not None else RedirectResponse("/", status_code=302)


@router.get(CARDS_PATH, include_in_schema=False)
@require_login
def decision_cards(
    request: Request,
    db: Session = Depends(get_db),
    kind: str | None = Query(default=None, max_length=20),
    first: int | None = Query(default=None, ge=1),
    shown: str = Query(default="", max_length=40_000, pattern=r"^(\d{1,12}(,\d{1,12})*)?$"),
) -> HTMLResponse:
    """Show the open questions as decision cards. Both interfaces have a page of this name with the same cards."""
    on_page = {int(number) for number in shown.split(",") if number}
    return templates.TemplateResponse("decisions.html", decisions_context(db, request, kind, first, on_page))


@router.get("/attention/delivery", include_in_schema=False)
@require_login
def delivery_documents(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show incomplete deliveries by destination and cause. The new interface has one list for both."""
    page = next_failed.failed_page(request, db)
    if page is not None:
        return page
    delivery = build_delivery_list(db, request, get_current_owner_id(request))
    return templates.TemplateResponse("attention/delivery.html", {"request": request, "delivery": delivery})


@router.get("/attention/failed", include_in_schema=False)
@require_login
def failed_documents(request: Request, db: Session = Depends(get_db)) -> Response:
    """Show processing failures and the actions available for each cause. The new interface has one list for both."""
    page = next_failed.failed_page(request, db)
    if page is not None:
        return page
    failed = build_failed_list(db, request, get_current_owner_id(request))
    failures = {
        document["id"]: {"step": document["step"], "error": document["error"], "cause": group["cause"]}
        for group in failed["groups"]
        for document in group["documents"]
    }
    return templates.TemplateResponse(
        "attention/failed.html",
        {
            "request": request,
            "ai_quality": failed["ai_quality"],
            "failed": failed,
            "reasons": reason_texts(db, failures, detect_language(request)),
            "allow_file_delete": settings.allow_file_delete,
        },
    )


@router.get("/attention/review", include_in_schema=False)
@require_login
def review_documents(
    request: Request,
    db: Session = Depends(get_db),
    page: int = Query(default=1, ge=1),
    group: ReviewGroup = "all",
    sort: ReviewSort = "newest",
) -> HTMLResponse:
    """Show one page of pending reviews with counts across the owner's entire queue."""
    limit = 25
    result = review_items(db, request, status="pending", sort=sort, offset=(page - 1) * limit, limit=limit, group=group)
    for item in result["items"]:
        # Leave missing fields empty in the inline editor instead of offering a literal "Unknown".
        metadata = item["file"]["ai_metadata"]
        for field, value in metadata.items():
            if isinstance(value, str) and value.strip().casefold() == "unknown":
                metadata[field] = None
    return templates.TemplateResponse(
        "attention/review.html",
        {
            "request": request,
            "reviews": result["items"],
            "ai_quality": {
                item["file_id"]: {
                    key: item[key] for key in ("quality_level", "next_quality_level", "ai_allowed", "uses_own_key")
                }
                for item in result["items"]
            },
            "counts": result["counts"],
            "page": result["page"],
            "pages": (result["total"] + limit - 1) // limit,
            "sort": sort,
            "group": group,
        },
    )


@router.get("/attention/questions", include_in_schema=False)
@require_login
def agent_questions(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Show the open questions of connected assistants."""
    questions = open_questions(db, get_current_owner_id(request))
    return templates.TemplateResponse(
        "attention/questions.html",
        {"request": request, "questions": questions, "later": later_options(detect_language(request))},
    )
