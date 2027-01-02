"""JSON work lists (failed, delivery, review counts) for the mobile app."""

from collections import Counter
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.config import settings
from app.database import get_db
from app.utils.attention import CAUSE_GONE, build_delivery_list, build_failed_list, short_delivery_error
from app.utils.i18n import detect_language, translate
from app.utils.start_page import attention_counts
from app.utils.user_scope import get_current_owner_id

router = APIRouter(prefix="/attention", tags=["attention"])

DbSession = Annotated[Session, Depends(get_db)]
MAX_PAGE_SIZE = 100


def _failed_actions(group: dict[str, Any]) -> list[str]:
    """Stable action keys the client may offer for a failure group."""
    if group["cause"] == "password":
        return ["unlock"]
    return ["retry", "reprocess"] if group["can_retry"] else []


def _delivery_actions(cause: str) -> list[str]:
    """Offer to send again only where the same copy can arrive this time."""
    return ["skip"] if cause in (CAUSE_GONE, "too_large") else ["resend", "skip"]


def _file_entry(doc: dict[str, Any]) -> dict[str, Any]:
    """Serialise one document row of a work list."""
    return {
        "id": doc["id"],
        "filename": doc.get("name") or doc.get("original_filename") or f"#{doc['id']}",
        "created_at": doc.get("created_at"),
    }


def _page(items: list[Any], page: int, page_size: int) -> list[Any]:
    start = (page - 1) * page_size
    return items[start : start + page_size]


@router.get("/summary")
@require_login
def attention_summary(request: Request, db: DbSession) -> dict[str, int]:
    """Counts of failed documents and of the questions of the current round, by kind, for the signed-in owner.

    Questions that can wait are not counted (:mod:`app.utils.question_levels`). ``other`` counts those that no other
    number contains (splits, people, due dates). ``failed_new`` are the failed documents that arrived lately, the only
    ones a badge should count.
    """
    from app.utils.attention_feed import UNCOUNTED_KINDS
    from app.utils.attention_items import KIND_AGENT_QUESTION, KIND_DELIVERY, KIND_MAIL, KIND_REVIEW
    from app.utils.question_levels import current_round

    owner_id = get_current_owner_id(request)
    kinds = Counter(str(item.kind) for item in current_round(db, owner_id))
    failed = attention_counts(db, request, owner_id)
    return {
        "failed": failed["failed"],
        "failed_new": failed.get("failed_new", failed["failed"]),
        "delivery": kinds[KIND_DELIVERY],
        "review": kinds[KIND_REVIEW],
        "questions": kinds[KIND_AGENT_QUESTION],
        "other": sum(kinds[kind] for kind in UNCOUNTED_KINDS),
        "mails": kinds[KIND_MAIL],
    }


@router.get("/failed")
@require_login
def attention_failed(
    request: Request,
    db: DbSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1),
) -> dict[str, Any]:
    """Failed documents grouped by cause, one page of documents at a time."""
    page_size = min(page_size, MAX_PAGE_SIZE)
    locale = detect_language(request)
    failed = build_failed_list(db, request, get_current_owner_id(request))
    rows = [(group, doc) for group in failed["groups"] for doc in group["documents"]]
    selected: dict[str, dict[str, Any]] = {}
    for group, doc in _page(rows, page, page_size):
        cause = group["cause"]
        entry = selected.setdefault(
            cause,
            {
                "cause": cause,
                "title": translate(f"attention.cause_{cause}_title", locale),
                "hint": translate(f"attention.cause_{cause}_hint", locale),
                "actions": _failed_actions(group),
                "count": group["count"],
                "files": [],
            },
        )
        entry["files"].append(_file_entry(doc))
    return {
        "total": failed["total"],
        "page": page,
        "page_size": page_size,
        "groups": list(selected.values()),
        "allow_delete": settings.allow_file_delete,
    }


@router.get("/delivery")
@require_login
def attention_delivery(
    request: Request,
    db: DbSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1),
    asked: Annotated[bool, Query(description="Only the documents of the current round of questions")] = False,
) -> dict[str, Any]:
    """Undelivered documents grouped by destination and cause, one page of documents at a time.

    With *asked* the list holds what ``delivery`` of the summary counts, and ``more`` says whether others exist.
    """
    from app.utils.attention_items import KIND_DELIVERY
    from app.utils.question_levels import current_round

    page_size = min(page_size, MAX_PAGE_SIZE)
    locale = detect_language(request)
    owner_id = get_current_owner_id(request)
    delivery = build_delivery_list(db, request, owner_id)
    now = (
        {int(i.file_id) for i in current_round(db, owner_id) if i.kind == KIND_DELIVERY and i.file_id}
        if asked
        else None
    )
    rows = [
        (destination, group, doc)
        for destination in delivery["destinations"]
        for group in destination["causes"]
        for doc in group["documents"]
        if now is None or doc["id"] in now
    ]
    selected: dict[tuple[str, str], dict[str, Any]] = {}
    for destination, group, doc in _page(rows, page, page_size):
        key = (destination["key"], group["cause"])
        file_ids = [one for one in group["file_ids"] if now is None or one in now]
        entry = selected.setdefault(
            key,
            {
                "cause": group["cause"],
                "title": translate(f"delivery_list.{group['cause']}", locale),
                "hint": translate(f"delivery_list.{group['cause']}_hint", locale),
                "actions": _delivery_actions(group["cause"]),
                "count": len(file_ids),
                # The whole group, not only this page, so that one tap can answer all of it.
                "file_ids": file_ids,
                "destination": {
                    "id": destination["integration_id"],
                    "name": destination["label"],
                    "type": destination["key"].removeprefix("upload_to_"),
                },
                "files": [],
            },
        )
        # The title explains the known causes; otherwise the message of the destination is all there is.
        error = short_delivery_error(doc["error"]) if group["cause"] == "other" else ""
        entry["files"].append({**_file_entry(doc), "error": error})
    return {
        "total": delivery["total"] if now is None else len({doc["id"] for _, _, doc in rows}),
        "more": now is not None
        and any(
            doc["id"] not in now for one in delivery["destinations"] for g in one["causes"] for doc in g["documents"]
        ),
        "page": page,
        "page_size": page_size,
        "groups": list(selected.values()),
    }


@router.get("/review")
@require_login
def attention_review(request: Request, db: DbSession) -> dict[str, Any]:
    """Documents to check in the current round, each with what is doubtful about it.

    ``total`` is the ``review`` of the summary; ``more`` says whether others can wait.
    """
    from app.models import FileRecord
    from app.utils.attention_items import KIND_REVIEW, document_name, visible_items
    from app.utils.decision_cards import card_details
    from app.utils.question_levels import ROUND_SIZE, rank_questions
    from app.utils.question_levels import asked as asked_now

    locale = detect_language(request)
    ranked = rank_questions(db, visible_items(db, get_current_owner_id(request), limit=None))
    items = [item for item in asked_now(ranked)[:ROUND_SIZE] if item.kind == KIND_REVIEW]
    rows = []
    for item in items:
        record = db.get(FileRecord, item.file_id)
        if record is None:
            continue
        rows.append(
            {
                "question_id": item.id,
                "file_id": record.id,
                "filename": document_name(record),
                "created_at": record.created_at,
                "why": card_details(db, item, record, locale).reason,
            }
        )
    return {
        "total": len(rows),
        "more": sum(one.item.kind == KIND_REVIEW for one in ranked) > len(items),
        "items": rows,
    }


class AnswerBody(BaseModel):
    """One of the item's fixed answers; questions of assistants also take the user's own words."""

    answer_key: str = Field(min_length=1, max_length=100)
    text: str | None = Field(default=None, max_length=1000)


@router.get("/items")
@require_login
def list_attention_items(
    request: Request,
    db: DbSession,
    order: Literal["soonest", "oldest"] = "soonest",
    first: Annotated[int | None, Query(description="Question to put before all others")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 500,
    level: Annotated[
        Literal["round", "wait", "all"], Query(description="The current round, what can wait, or everything")
    ] = "round",
) -> dict[str, Any]:
    """Open questions the signed-in person may answer: their own and those of Tribes they administer (#1585).

    ``ways`` of a failed delivery are the ways out that can help, each with the request that takes it; ``null`` when
    several storages are concerned. ``versions`` of a duplicate are the new document and the one in the archive, or
    ``null`` when the reader may not see both.
    """
    from app.utils.attention_feed import feed_entry, in_order
    from app.utils.attention_items import KIND_DELIVERY, KIND_DUPLICATE, visible_items
    from app.utils.duplicate_card import both_versions
    from app.utils.question_levels import LEVEL_WAIT, ROUND_SIZE, asked, rank_questions
    from app.views.decision_delivery import ways_out

    ranked = rank_questions(db, visible_items(db, get_current_owner_id(request), limit=None))
    levels = {int(one.item.id): one.level for one in ranked}
    can_wait = [one.item for one in ranked if one.level == LEVEL_WAIT]
    if level == "round":
        items = asked(ranked)[:ROUND_SIZE]
        # A tapped notification may be about a question outside the round.
        items += [one.item for one in ranked if one.item.id == first and one.item not in items]
    else:
        items = can_wait if level == "wait" else [one.item for one in ranked]
    items = in_order(items, levels, oldest=order == "oldest", first=first)
    locale = detect_language(request)
    entries = []
    for item in items[:limit]:
        entry = {**feed_entry(db, item, locale), "level": levels[int(item.id)]}
        if item.kind == KIND_DELIVERY:
            entry["ways"] = ways_out(db, request, item, entry["problems"], locale)
        if item.kind == KIND_DUPLICATE:
            entry["versions"] = both_versions(db, request, item, locale)
        entries.append(entry)
    return {"total": len(items), "can_wait": len(can_wait), "items": entries}


def _answer_channel(request: Request) -> str:
    """Where the answer comes from: a browser session, the app or another holder of an API token.

    Only for the record: the app says so itself, and ``app`` allows nothing that ``api`` does not.
    """
    from app.utils.token_scopes import APP, request_token_scopes

    scopes = request_token_scopes(request)
    if scopes is None:
        return "web"
    return "app" if APP in scopes or request.headers.get("x-docuelevate-client") == "app" else "api"


def _refuse_own_question(request: Request, db: Session, item_id: int) -> None:
    """Refuse a limited token that may also ask questions: an assistant must not answer its own (#1563)."""
    from app.models import AttentionItem
    from app.utils.token_scopes import ALL, QUESTIONS_WRITE, request_token_scopes

    scopes = request_token_scopes(request)
    if scopes is None or ALL in scopes or QUESTIONS_WRITE not in scopes:
        return
    item = db.get(AttentionItem, item_id)
    if item is not None and not item.agent_may_answer:
        raise HTTPException(status_code=403, detail="A token that asks questions cannot answer them")


@router.post("/items/{item_id}/answer")
@require_login
def answer_attention_item(request: Request, item_id: int, body: AnswerBody, db: DbSession) -> dict[str, Any]:
    """Answer one question with one of its fixed answers; the same check applies to every channel (#1585)."""
    from app.utils.attention_feed import confirmation
    from app.utils.attention_items import (
        AlreadyAnswered,
        InvalidOption,
        NotAllowed,
        NotFound,
        answer_question,
        item_to_dict,
    )

    owner_id, channel = get_current_owner_id(request), _answer_channel(request)
    _refuse_own_question(request, db, item_id)
    try:
        item, result = answer_question(db, item_id, body.answer_key, owner_id, channel, body.text)
    except (NotFound, NotAllowed):
        # Same answer for "missing" and "not yours": do not disclose other people's items.
        raise HTTPException(status_code=404, detail="Question not found") from None
    except AlreadyAnswered:
        raise HTTPException(status_code=409, detail="This question was already answered") from None
    except InvalidOption:
        raise HTTPException(status_code=422, detail="Not one of the answers") from None
    locale = detect_language(request)
    return {
        "item": item_to_dict(item, locale),
        "result": result,
        "confirmation": confirmation(db, item, body.answer_key, result, locale),
    }


class GroupBody(BaseModel):
    """The questions that get the same answer, or lose it again."""

    item_ids: list[int] = Field(min_length=1, max_length=200)


class GroupAnswerBody(GroupBody):
    """One of the fixed answers, for all of the questions."""

    answer_key: str = Field(min_length=1, max_length=100)


def _group_result(result: Any, sentence: str) -> dict[str, Any]:
    """Serialise what became of a group; a title is only given for questions the person may answer."""
    return {"done": result.done, "settled": result.settled, "failed": result.failed, "confirmation": sentence}


@router.post("/item-groups/answer")
@require_login
def answer_attention_group(request: Request, body: GroupAnswerBody, db: DbSession) -> dict[str, Any]:
    """Give up to 200 similar questions the same answer; each is checked and answered on its own (#1931)."""
    from app.utils.attention_items import LATER_DAYS, InvalidOption
    from app.utils.question_groups import answer_group
    from app.utils.split_start import undo_seconds

    owner_id = get_current_owner_id(request)
    try:
        result = answer_group(db, body.item_ids, body.answer_key, owner_id, _answer_channel(request))
    except InvalidOption:
        raise HTTPException(status_code=422, detail="Not one of the answers") from None
    key = "later" if body.answer_key in LATER_DAYS else "answered"
    locale = detect_language(request)
    sentence = translate(f"decision_cards.group.{key}", locale, count=len(result.done))
    if not result.splitting:
        return _group_result(result, sentence)
    splitting = translate("decision_cards.group.splitting", locale, count=result.splitting)
    sentence = splitting if result.splitting == len(result.done) else f"{sentence}. {splitting}"
    return {**_group_result(result, sentence), "undo_seconds": undo_seconds()}


@router.post("/item-groups/undo")
@require_login
def undo_attention_group(request: Request, body: GroupBody, db: DbSession) -> dict[str, Any]:
    """Take the answers to up to 200 questions back, where nothing happened to them since (#1931)."""
    from app.utils.question_groups import undo_group

    result = undo_group(db, body.item_ids, get_current_owner_id(request))
    sentence = translate("decision_cards.group.reopened", detect_language(request), count=len(result.done))
    return _group_result(result, sentence)


@router.post("/missing-page/{file_id}/keep", status_code=204)
@require_login
def keep_letter_without_page(request: Request, file_id: int, db: DbSession) -> None:
    """Do not ask again about the missing page of one of the user's own letters (#1753)."""
    from app.models import FileRecord
    from app.utils.letter_questions import keep_incomplete
    from app.utils.start_page import own_files

    owner_id = get_current_owner_id(request)
    record = own_files(db.query(FileRecord).filter(FileRecord.id == file_id), request, owner_id).first()
    if record is None:
        raise HTTPException(status_code=404, detail="File not found")
    keep_incomplete(db, record, owner_id)


@router.get("/letters/{file_id}/mark")
@require_login
def mark_reason_on_letter(request: Request, file_id: int, db: DbSession) -> dict[str, float]:
    """Return where the first page names the person a waiting letter is probably for, in percent of the page.

    Only for letters whose question the user may answer. ``404`` when nothing on the page can be marked.
    """
    from app.tasks.document_split import source_pdf_path
    from app.utils.letter_questions import find_on_first_page, letters_without_person, likely_people
    from app.utils.tribe_people import tribe_people

    owner_id = get_current_owner_id(request)
    record = next((letter for letter in letters_without_person(db, owner_id) if letter.id == file_id), None)
    if record is None:
        raise HTTPException(status_code=404, detail="File not found")
    members = [person for person in tribe_people(db, owner_id) if record.tribe_id in person.tribe_ids]
    values = [reason["value"] for reason in likely_people(db, record, members).reasons if reason["value"]]
    path = source_pdf_path(record)
    db.close()  # give the connection back before the slow part
    for value in values if path else []:
        if (place := find_on_first_page(str(path), value)) is not None:
            return place
    raise HTTPException(status_code=404, detail="Nothing to mark")
