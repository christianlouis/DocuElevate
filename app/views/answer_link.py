"""Public page that answers one question from a link, without signing in (#1586)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, Form, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.middleware.audit_log import get_client_ip
from app.middleware.rate_limit import require_answer_link_rate_limit
from app.models import AttentionAnswerLink, AttentionItem, DocumentFact, FileRecord, UserProfile
from app.utils import answer_links, calendar_answers, notification_plan
from app.utils.attention_items import (
    KIND_LETTER,
    KIND_SPLIT,
    OPEN_WEB,
    AttentionError,
    card_url,
    describe,
    is_sensitive,
    later_options,
)
from app.utils.audit_service import record_event
from app.utils.decision_cards import card_details
from app.utils.i18n import detect_language, translate
from app.utils.log_masking import install_access_log_filter
from app.views.base import APIRouter, follow_account, get_db, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_answer_link_rate_limit)])
install_access_log_filter()

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
_PREVIEW_WIDTH = 480


def _page(request: Request, state: str, locale: str, status_code: int = 200, **context: Any) -> Any:
    return templates.TemplateResponse(
        "answer_link.html",
        {
            "request": request,
            "app_version": settings.version,
            "state": state,
            "current_locale": locale,
            "_": lambda key, **kwargs: translate(key, locale, **kwargs),
            **context,
        },
        status_code=status_code,
        headers=_HEADERS,
    )


def _closed(request: Request) -> Any:
    """The same answer for unknown, expired, used and settled links, so nothing about a secret leaks."""
    return _page(request, "closed", detect_language(request), 404)


def _locale(request: Request, db: Session, owner_id: str) -> str:
    """Return the language of the person's account, else that of the browser."""
    chosen = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar()
    return str(chosen or detect_language(request))


def _question_page(
    request: Request,
    db: Session,
    token: str,
    found: tuple[AttentionAnswerLink, AttentionItem],
    *,
    preselected: str | None = None,
    status_code: int = 200,
    problem: str | None = None,
) -> Any:
    link, item = found
    locale = _locale(request, db, str(link.owner_id))
    follow_account(request, db, str(link.owner_id))
    record = db.get(FileRecord, item.file_id) if item.file_id else None
    hidden = is_sensitive(record) or item.kind == KIND_LETTER
    question, options = describe(db, item, locale, hide_title=hidden)
    card = card_details(db, item, record, locale)
    allowed = {option["key"] for option in answer_links.answers_by_link(item)} - card.futile
    # What an answer does is said for everything but the split, whose words stand above the buttons.
    says = {} if hidden or item.kind == KIND_SPLIT else card.consequences
    answers = [{**option, "says": says.get(option["key"])} for option in options if option["key"] in allowed]
    pages = answer_links.preview_pages(db, item)
    return _page(
        request,
        "question",
        locale,
        status_code,
        token=token,
        proof=answer_links.csrf_proof(token),
        question=question,
        hidden=hidden,
        agent_name=item.agent_name,
        answers=answers,
        later=later_options(locale),
        preselected=preselected if preselected in allowed else None,
        web_url=card_url(item) if hidden or any(option["key"] == OPEN_WEB for option in options) else None,
        parts=pages,
        known=[] if hidden else [one for one in (card.background, *([] if pages else card.lines), card.reason) if one],
        effect=card.consequences["correct"] if item.kind == KIND_SPLIT else None,
        problem=problem,
    )


def _date_page(
    request: Request,
    db: Session,
    token: str,
    found: tuple[str, DocumentFact, FileRecord],
    *,
    status_code: int = 200,
    problem: str | None = None,
) -> Any:
    """Ask whether a date from the calendar is done. It names what the calendar entry says, never the document."""
    owner_id, fact, record = found
    locale = notification_plan.language_of(db, owner_id)
    follow_account(request, db, owner_id)
    hidden = is_sensitive(record)
    question = (
        translate("attention_items.question.hidden", locale)
        if hidden
        else translate("calendar_feed.answer_question", locale, label=str(fact.label or "")[:80])
    )
    return _page(
        request,
        "question",
        locale,
        status_code,
        token=token,
        proof=answer_links.csrf_proof(token),
        question=question,
        hidden=hidden,
        answers=[{"key": calendar_answers.DONE, "label": translate(calendar_answers.answer_label_key(fact), locale)}],
        web_url=f"/files/{record.id}",
        problem=problem,
    )


def _mark_date_done(request: Request, db: Session, token: str, answer_key: str, csrf_token: str) -> Any:
    found = calendar_answers.open_fact(db, token)
    if found is None or answer_key != calendar_answers.DONE:
        return _closed(request)
    if not answer_links.is_csrf_proof(token, csrf_token):
        logger.warning("[SECURITY] CSRF_VALIDATION_FAILED on a calendar link")
        return _date_page(request, db, token, found, status_code=403, problem="try_again")
    done = calendar_answers.mark_done(db, token)
    if done is None:
        return _closed(request)
    owner_id, fact, _record = done
    locale = notification_plan.language_of(db, owner_id)
    _audit_date(db, request, "fact_done", owner_id, fact)
    follow_account(request, db, owner_id)
    return _page(
        request,
        "done",
        locale,
        token=token,
        proof=answer_links.csrf_proof(token),
        answer=translate(calendar_answers.answer_label_key(fact), locale),
        reversible=True,
    )


@router.get("/a/{token}", include_in_schema=False)
def show_question(
    token: str, request: Request, o: str | None = Query(None, max_length=100), db: Session = Depends(get_db)
) -> Any:
    """Show the question and its answers. Never changes anything: mail programs open links on their own."""
    if calendar_answers.is_calendar_token(token):
        dated = calendar_answers.open_fact(db, token)
        return _date_page(request, db, token, dated) if dated is not None else _closed(request)
    found = answer_links.open_link(db, token)
    if found is None:
        return _closed(request)
    return _question_page(request, db, token, found, preselected=o)


@router.post("/a/{token}", include_in_schema=False)
def give_answer(
    token: str,
    request: Request,
    answer_key: str = Form("", max_length=100),
    csrf_token: str = Form("", max_length=128),
    db: Session = Depends(get_db),
) -> Any:
    """Answer the question once and confirm it."""
    if calendar_answers.is_calendar_token(token):
        return _mark_date_done(request, db, token, answer_key, csrf_token)
    found = answer_links.open_link(db, token)
    if found is None:
        return _closed(request)
    if not answer_links.is_csrf_proof(token, csrf_token):
        logger.warning("[SECURITY] CSRF_VALIDATION_FAILED on an answer link")
        return _question_page(request, db, token, found, status_code=403, problem="try_again")
    link, item = found
    owner_id, item_id = str(link.owner_id), int(item.id)
    try:
        done = answer_links.answer(db, token, answer_key)
    except AttentionError:
        return _closed(request)
    except HTTPException as exc:
        logger.warning("Answer link action refused for item %s: %s", item_id, exc.status_code)
        found = answer_links.open_link(db, token)
        return (
            _question_page(request, db, token, found, status_code=409, problem="failed") if found else _closed(request)
        )
    if done is None:
        return _closed(request)
    item, result, reversible = done
    locale = _locale(request, db, owner_id)
    answers = [*describe(db, item, locale)[1], *later_options(locale)]
    label = next((o["label"] for o in answers if o["key"] == answer_key), answer_key)
    _audit(db, request, "attention_answered", owner_id, item, answer_key)
    follow_account(request, db, owner_id)
    return _page(
        request,
        "done",
        locale,
        token=token,
        proof=answer_links.csrf_proof(token),
        answer=label,
        reversible=reversible,
        splitting=result.get("splitting"),
    )


@router.post("/a/{token}/undo", include_in_schema=False)
def take_back(
    token: str, request: Request, csrf_token: str = Form("", max_length=128), db: Session = Depends(get_db)
) -> Any:
    """Take the answer back and show the question again."""
    if not answer_links.is_csrf_proof(token, csrf_token):
        return _page(request, "closed", detect_language(request), 403)
    if calendar_answers.is_calendar_token(token):
        dated = calendar_answers.undo(db, token)
        if dated is None:
            return _closed(request)
        _audit_date(db, request, "fact_reopened", dated[0], dated[1])
        return _date_page(request, db, token, dated, problem="undone")
    item = answer_links.undo(db, token)
    found = answer_links.open_link(db, token) if item is not None else None
    if item is None or found is None:
        return _closed(request)
    _audit(db, request, "attention_answer_undone", str(found[0].owner_id), item, None)
    return _question_page(request, db, token, found, problem="undone")


def _stop_page(request: Request, db: Session, token: str, *, stopped: bool, status_code: int = 200) -> Any:
    plan = notification_plan.plan_by_stop_token(db, token)
    if plan is None:
        return _closed(request)
    follow_account(request, db, str(plan.owner_id))
    return _page(
        request,
        "mail_stopped" if stopped else "mail_stop",
        notification_plan.language_of(db, str(plan.owner_id)),
        status_code,
        token=token,
        proof=answer_links.csrf_proof(token),
    )


@router.get("/a/{token}/mail", include_in_schema=False)
def ask_to_stop_mail(token: str, request: Request, db: Session = Depends(get_db)) -> Any:
    """Ask whether the daily mail should end; the link is in every such mail. Changes nothing."""
    return _stop_page(request, db, token, stopped=False)


@router.post("/a/{token}/mail", include_in_schema=False)
def stop_mail(
    token: str, request: Request, csrf_token: str = Form("", max_length=128), db: Session = Depends(get_db)
) -> Any:
    """Switch the daily mail off, also for people who cannot sign in."""
    plan = notification_plan.plan_by_stop_token(db, token)
    if plan is not None and not answer_links.is_csrf_proof(token, csrf_token):
        return _stop_page(request, db, token, stopped=False, status_code=403)
    if plan is not None and plan.digest_enabled:
        plan.digest_enabled = False
        db.commit()
        record_event(
            db,
            action="daily_mail_stopped",
            user=str(plan.owner_id),
            resource_type="notification_plan",
            resource_id=str(plan.id),
            ip_address=get_client_ip(request),
            details={"channel": "mail"},
        )
    return _stop_page(request, db, token, stopped=True)


@router.get("/a/{token}/page/{page}", include_in_schema=False)
async def page_picture(token: str, page: int, request: Request, db: Session = Depends(get_db)) -> Response:
    """Return the first page of a proposed document, for the split question only."""
    from app.api.document_splits import _cached_thumbnail
    from app.tasks.document_split import source_pdf_path

    found = answer_links.open_link(db, token)
    item = found[1] if found else None
    if item is None or page not in {part["start"] for part in answer_links.preview_pages(db, item)}:
        return Response(status_code=404, headers=_HEADERS)
    record = db.get(FileRecord, item.file_id)
    path = source_pdf_path(record) if record is not None else None
    file_id = int(item.file_id or 0)
    db.close()  # give the connection back before the slow part
    image = await run_in_threadpool(_cached_thumbnail, file_id, path, page, _PREVIEW_WIDTH) if path else None
    if image is None:
        return Response(status_code=404, headers=_HEADERS)
    return Response(content=image, media_type="image/png", headers=_HEADERS)


def _audit(
    db: Session, request: Request, action: str, owner_id: str, item: AttentionItem, answer_key: str | None
) -> None:
    record_event(
        db,
        action=action,
        user=owner_id,
        resource_type="attention_item",
        resource_id=str(item.id),
        ip_address=get_client_ip(request),
        details={"channel": answer_links.CHANNEL, "kind": item.kind, "answer": answer_key},
    )


def _audit_date(db: Session, request: Request, action: str, owner_id: str, fact: DocumentFact) -> None:
    record_event(
        db,
        action=action,
        user=owner_id,
        resource_type="document_fact",
        resource_id=str(fact.id),
        ip_address=get_client_ip(request),
        details={"channel": "calendar"},
    )
