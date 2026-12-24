"""Decision cards: every open question on one card, answered with one tap, in both interfaces.

The browser sends an answer only when the time to take it back is over, because some answers hand a letter over, file
it or let a sender in. See ``frontend/static/js/decision-cards.js``.
"""

from collections import Counter
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.utils.attention_feed import feed_entry, in_order
from app.utils.attention_items import (
    KIND_AGENT_QUESTION,
    KIND_ASSIGN,
    KIND_DELIVERY,
    KIND_EMERGENCY,
    KIND_FACT_DUE,
    KIND_MAIL,
    KIND_REVIEW,
    KIND_SPLIT,
    KINDS,
    OPEN_WEB,
    visible_items,
    without_later,
)
from app.utils.features import feature_enabled
from app.utils.i18n import detect_language, translate
from app.utils.user_scope import get_current_owner_id
from app.views.start_tasks import DECISIONS_PATH as CARDS_PATH
from app.views.start_tasks import MAIL_ADDRESS_PATH

CARDS_AT_ONCE = 10

LIST_PATHS = {
    KIND_REVIEW: "/attention/review",
    KIND_SPLIT: "/files/splits",
    KIND_DELIVERY: "/attention/delivery",
    KIND_FACT_DUE: "/upcoming",
    KIND_AGENT_QUESTION: "/attention/questions",
    KIND_MAIL: MAIL_ADDRESS_PATH,
    KIND_EMERGENCY: "/account/emergency-folder",
}
"""Where the same kind of question can be worked through as a list."""


def _card(entry: dict[str, Any], locale: str) -> dict[str, Any]:
    """Return what the template shows of one question."""
    options = without_later(entry["options"])
    for option in options:
        if option["key"] == OPEN_WEB:
            option["label"] = translate(f"decision_cards.open.{entry['kind']}", locale)
            option["href"] = entry["url"]
    # The page of the stacks can open the one the question is about.
    look = f"{entry['url']}?scan={entry['file_id']}" if entry["kind"] == KIND_SPLIT else f"/files/{entry['file_id']}"
    # Whoever gives a letter to somebody may not be able to open it.
    can_look = bool(entry["file_id"]) and entry["kind"] != KIND_ASSIGN
    return {**entry, "options": options, "look": look if can_look else None}


def decisions_context(db: Session, request: Request, kind: str | None, first: int | None) -> dict[str, Any]:
    """Return the first cards, optionally of one *kind* only or with the question *first* before all others."""
    locale = detect_language(request)
    items = visible_items(db, get_current_owner_id(request))
    kind = kind if kind in KINDS else None
    chosen = [item for item in items if kind is None or item.kind == kind]
    counts = Counter(str(item.kind) for item in items)
    shown = in_order(chosen, oldest=False, first=first)[:CARDS_AT_ONCE]
    list_path = LIST_PATHS.get(kind or "")
    if kind == KIND_FACT_DUE and not feature_enabled("tax_and_deadlines"):
        list_path = None
    return {
        "request": request,
        "cards": [_card(feed_entry(db, item, locale), locale) for item in shown],
        "total": len(chosen),
        "others": len(items) - counts[kind] if kind else 0,
        "kind": kind,
        "list_path": list_path,
        "cards_path": CARDS_PATH,
    }
