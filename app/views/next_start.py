"""Start page of the new interface: whose post arrived, and what still needs an answer (#1751)."""

import logging
from collections import Counter
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import AttentionItem, FileRecord, InboundAddress, IntegrationDirection, UserIntegration
from app.services import tips
from app.services.mail_copies import paused_query
from app.services.missing_documents import known_count
from app.services.payment_matching import open_suggestions
from app.services.storage_copies import open_questions
from app.services.trial_journey import trial_of
from app.utils.attention_items import (
    KIND_AGENT_QUESTION,
    KIND_ASSIGN,
    KIND_DELIVERY,
    KIND_DUPLICATE,
    KIND_EMERGENCY,
    KIND_FACT_DUE,
    KIND_LETTER,
    KIND_MAIL,
    KIND_MATTER,
    KIND_REVIEW,
    KIND_SPLIT,
    visible_items,
)
from app.utils.features import feature_enabled, home_mode
from app.utils.i18n import detect_language, format_number, translate
from app.utils.letter_questions import KIND_MISSING_PAGE, incomplete_letters
from app.utils.question_block import unfinished_block
from app.utils.question_levels import LEVEL_WAIT, ROUND_SIZE, asked, rank_questions
from app.utils.shelf import build_shelf
from app.utils.start_page import attention_counts, setup_checklist
from app.utils.tribe_people import tribe_people
from app.utils.upcoming import DUE_NOW, due_now
from app.utils.user_scope import get_current_owner_id
from app.views.base import render_next_page
from app.views.decisions import CARDS_PATH
from app.views.missing_documents import MISSING_PATH
from app.views.next_ask import ASK_PATH
from app.views.start_tasks import PAYMENTS_PATH, PLACES_PATH

logger = logging.getLogger(__name__)

QUESTION_ORDER = (
    KIND_EMERGENCY,
    KIND_LETTER,
    KIND_DUPLICATE,
    KIND_ASSIGN,
    KIND_SPLIT,
    KIND_REVIEW,
    KIND_MATTER,
    KIND_AGENT_QUESTION,
    KIND_MAIL,
    KIND_FACT_DUE,
    KIND_DELIVERY,
)
"""Kinds of questions in the order of their cards."""

CARD_KINDS = frozenset(
    {KIND_REVIEW, KIND_AGENT_QUESTION, KIND_MAIL, KIND_FACT_DUE, KIND_MATTER, KIND_LETTER, KIND_DUPLICATE}
)
"""Kinds whose card leads to the decision cards. The others have a page that does more: names, scissors, all at once."""

LETTERS_PER_COMPARTMENT = 3
LETTERS_WHEN_ALONE = 6


def _question_path(item: AttentionItem, mobile_app: bool) -> str:
    """Return the page that answers this kind of question. The app shows the cards itself."""
    if item.kind in CARD_KINDS and not mobile_app:
        return f"{CARDS_PATH}?kind={item.kind}"
    if item.kind == KIND_FACT_DUE:
        return "/upcoming" if feature_enabled("tax_and_deadlines") else f"/files/{item.file_id}"
    return {
        KIND_ASSIGN: ASK_PATH,
        KIND_SPLIT: "/files/splits",
        KIND_REVIEW: "/attention/review",
        KIND_DELIVERY: "/attention/delivery",
        KIND_AGENT_QUESTION: "/attention/questions",
        KIND_EMERGENCY: "/account/emergency-folder",
    }.get(str(item.kind), "/")


def _question_cards(db: Session, items: list[AttentionItem], mobile_app: bool) -> list[dict[str, Any]]:
    """Return one card per kind of question: the first letter it is about, and how many more there are."""
    first: dict[str, AttentionItem] = {}
    for item in items:
        first.setdefault(str(item.kind), item)
    counts = Counter(str(item.kind) for item in items)
    file_ids = [item.file_id for item in first.values() if item.file_id]
    # The user may answer these questions, which is what decides whether they may know the letter's title.
    titles = {}
    if file_ids:
        rows = db.query(FileRecord.id, FileRecord.document_title, FileRecord.original_filename)
        titles = {
            row.id: row.document_title or row.original_filename for row in rows.filter(FileRecord.id.in_(file_ids))
        }
    return [
        {
            "key": kind,
            "path": _question_path(first[kind], mobile_app),
            "file_id": first[kind].file_id,
            "title": titles.get(first[kind].file_id) or (first[kind].question if not first[kind].file_id else ""),
            "more": counts[kind] - 1,
        }
        for kind in QUESTION_ORDER
        # Apps in use have no text for these cards. Push, mail and the conversation tell about them.
        if kind in first
        and not (mobile_app and kind in (KIND_MAIL, KIND_EMERGENCY, KIND_MATTER, KIND_LETTER, KIND_DUPLICATE))
    ]


def _due_card(db: Session, request: Request, owner_id: str | None) -> dict[str, Any]:
    """Return the card about payments and dates that are due now, with their number as ``count``.

    Its text comes as the title, which apps in use show as it is.
    """
    due, language = due_now(db, request, owner_id), detect_language(request)
    parts = [translate(f"next.start.due_{name}", language, count=due[name]) for name in DUE_NOW if due[name]]
    return {
        "key": KIND_FACT_DUE,
        "path": "/upcoming",
        "file_id": due["file_id"],
        "title": " · ".join(parts),
        "more": 0,
        "group": next((name for name in DUE_NOW if due[name]), ""),
        "number": next((due[name] for name in DUE_NOW if due[name]), 0),
        "count": sum(due[name] for name in DUE_NOW),
    }


def _lead(
    language: str, name: str, questions: list[AttentionItem], cards: list[dict[str, Any]], mobile_app: bool
) -> dict[str, str] | None:
    """Return the one thing the heading names and its button opens, or ``None`` when nothing is left to do.

    Questions come first, then what is due, then the first of the other cards. The heading only ever counts what stands
    behind its button: payments and unreadable letters are no questions.
    """

    def say(key: str, **values: Any) -> str:
        return translate(f"next.start.{key}", language, **values)

    if questions:
        count, kinds = len(questions), {str(item.kind) for item in questions}
        key = ("one_question" if count == 1 else "questions") + ("_name" if name else "")
        return {
            "key": "questions",
            "heading": say(key, count=format_number(count, language), name=name),
            "action": say("act.questions"),
            "path": _question_path(questions[0], mobile_app) if len(kinds) == 1 else CARDS_PATH,
        }
    card = next((one for one in cards if one["key"] == KIND_FACT_DUE), cards[0] if cards else None)
    if card is None:
        return None
    heading = say(f"ask.{card['key']}")
    if card["key"] in (KIND_FACT_DUE, "failed"):
        heading = say(
            f"lead.{card['group']}{'_one' if card['number'] == 1 else ''}",
            count=format_number(card["number"], language),
        )
    return {"key": card["key"], "heading": heading, "action": card["action"], "path": card["path"]}


def _open_work(
    db: Session, request: Request, owner_id: str | None, name: str, mobile_app: bool
) -> tuple[int, dict[str, str] | None, list[dict[str, Any]], bool]:
    """Return how many things are open, the one to start with, what leads to all of them, and whether some can wait.

    Nobody is asked more than one round at a time. The number is only for apps in use, which call all of it questions.
    """
    from app.auth import get_current_user
    from app.services.bootstrap_admin import needs_own_admin_account

    ranked = rank_questions(db, visible_items(db, owner_id, limit=None))
    items = asked(ranked)[:ROUND_SIZE]
    due = None
    if feature_enabled("tax_and_deadlines"):  # the card counts what the page behind it shows as due now
        due = _due_card(db, request, owner_id)
    questions = [item for item in items if item.kind != KIND_FACT_DUE] if due else items
    cards = _question_cards(db, questions, mobile_app)
    total = len(questions)
    if due and due["count"]:
        total += due.pop("count")
        before = QUESTION_ORDER[: QUESTION_ORDER.index(KIND_FACT_DUE)]
        cards.insert(sum(card["key"] in before for card in cards), due)
    if incomplete := incomplete_letters(db, request, owner_id):
        total += len(incomplete)
        cards.insert(
            sum(card["key"] == KIND_ASSIGN for card in cards),
            {
                "key": KIND_MISSING_PAGE,
                "path": f"{ASK_PATH}?kind=page",
                "file_id": incomplete[0].id,
                "title": incomplete[0].document_title or incomplete[0].original_filename,
                "more": len(incomplete) - 1,
            },
        )

    def add(key: str, count: int, path: str, title: str = "") -> None:
        nonlocal total
        if count:
            total += count
            card = {"key": key, "path": path, "file_id": None, "title": title, "count": count, "more": 0}
            cards.append({**card, "group": key, "number": count})

    add("failed", attention_counts(db, request, owner_id)["failed"], "/attention/failed")
    if owner_id:
        for year, count in open_suggestions(db, owner_id).items():  # one card per year (#1806)
            add("payments", count, f"{PAYMENTS_PATH}/{year}", str(year))
        paused = db.query(func.count(UserIntegration.id)).filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.paused_at.isnot(None),
        )
        copies = paused_query(db, owner_id).with_entities(func.count(InboundAddress.id))
        paused_count, copies_count = db.query(paused.scalar_subquery(), copies.scalar_subquery()).one()
        add("paused", paused_count, "/integrations")
        if not mobile_app:  # apps in use have no text for this card
            add("mail_copies", copies_count, "/account/mail-address")
            add("storage_copy", open_questions(db, owner_id), PLACES_PATH)
    if not mobile_app and feature_enabled("tax_and_deadlines"):
        add("missing", known_count(owner_id), MISSING_PATH)
    if home_mode() and needs_own_admin_account(db, get_current_user(request)):
        add("setup", 1, "/onboarding")
    language = detect_language(request)
    for card in cards:
        card["action"] = translate(f"next.start.act.{card['key']}", language)
    lead = _lead(language, name, questions, cards, mobile_app)
    # A block of cards that was begun comes before everything else: only the rest of it is missing.
    if not mobile_app and (begun := unfinished_block(request, [int(one.item.id) for one in ranked])):
        done, left = begun
        lead = {
            "key": "questions",
            "heading": translate("next.start.lead.block", language, done=done, count=done + left, left=left),
            "action": translate("next.start.act.block", language),
            "path": CARDS_PATH,
        }
    for card in cards:
        card.pop("group", None)
        card.pop("number", None)
    return min(total, ROUND_SIZE), lead, cards, any(one.level == LEVEL_WAIT for one in ranked)


def _tip(db: Session, request: Request, owner_id: str | None) -> dict[str, str] | None:
    """Return the one tip for a quiet start page (#2142). It never stands in the way of the page."""
    try:
        return tips.current(db, request, owner_id)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Could not look for a tip (%s)", type(exc).__name__)
        return None


def start_context(db: Session, request: Request, name: str, *, mobile_app: bool = False) -> dict[str, Any]:
    """Return what the start page shows. The iPhone app gets the same through ``/api/mobile/start``."""
    owner_id = get_current_owner_id(request)
    people = tribe_people(db, owner_id, name)
    per_person = LETTERS_WHEN_ALONE if len(people) == 1 else LETTERS_PER_COMPARTMENT
    shelf = build_shelf(db, request, people, per_person)
    total, lead, cards, can_wait = _open_work(db, request, owner_id, name, mobile_app)
    # Somebody who tries DocuElevate sees which steps of the setup are left (#1507).
    in_trial = owner_id is not None and not mobile_app and trial_of(db, owner_id) is not None
    return {
        "me": people[0],
        "greeting_name": name,
        "shelf": shelf,
        "letters": sum(compartment.total for compartment in shelf),
        "new_letters": sum(compartment.new for compartment in shelf),
        "added": sum(compartment.added for compartment in shelf),
        "open_total": total,
        "lead": lead,
        "cards": cards,
        "can_wait": can_wait,
        "tip": None if cards or mobile_app or in_trial else _tip(db, request, owner_id),
        **({"checklist": setup_checklist(db, request, str(owner_id))} if in_trial else {}),
    }


def next_start_page(request: Request, db: Session, name: str) -> Response | None:
    """Return the new start page, or ``None`` when this request gets the classic one."""
    return render_next_page(request, "start.html", lambda: start_context(db, request, name), db)
