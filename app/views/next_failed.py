"""Letters that could not be read or filed, in the new interface (#1862).

The classic interface has one page for each. Both addresses show this one list: every group has its reason in plain
words, one main action and a way to leave it. The actions are the ones of the classic pages; see ``failed.js``.
"""

from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.config import settings
from app.utils.attention import (
    CAUSE_DAMAGED,
    CAUSE_MISSING_FILE,
    CAUSE_OTHER,
    CAUSE_PASSWORD,
    CAUSE_TOO_COMPLEX,
    CAUSE_WRONG_TYPE,
    build_delivery_list,
    build_failed_list,
)
from app.utils.pdf_unlock import saved_passwords
from app.utils.user_scope import get_current_owner_id
from app.views.base import render_next_page

SHOWN_AT_ONCE = 10

READ_ACTIONS = {
    CAUSE_PASSWORD: "password",
    CAUSE_DAMAGED: "upload",
    CAUSE_WRONG_TYPE: "upload",
    CAUSE_TOO_COMPLEX: "upload",
    CAUSE_MISSING_FILE: "upload",
    CAUSE_OTHER: "read",
}
"""What helps when a letter could not be read. Every cause of ``FAILURE_CAUSES`` needs one."""

FILE_ACTIONS = {"too_large": "options", "sign_in": "connect", "unreachable": "file", "other": "file"}
"""What helps when a letter could not be filed. Every cause of ``DELIVERY_CAUSES`` needs one."""


def _unread(db: Session, request: Request, owner_id: str | None) -> tuple[list[dict[str, Any]], int]:
    """Return the groups that could not be read, and how many letters the classic limit leaves out."""
    failed = build_failed_list(db, request, owner_id)
    quality = failed["ai_quality"]
    groups = []
    for group in failed["groups"]:
        action = READ_ACTIONS[group["cause"]]
        letters = []
        for letter in group["documents"]:
            # Without AI reading again is refused, so the letter itself is the way on.
            can_read = quality[letter["id"]]["ai_allowed"]
            letters.append({**letter, "action": action if action != "read" or can_read else "open"})
        groups.append(
            {
                "reason": f"read_{group['cause']}",
                "action": action,
                "destination": "",
                "place": "",
                "letters": letters,
                "together": [one["id"] for one in letters if one["action"] in ("read", "password")],
                "leave": "trash" if settings.allow_file_delete else "",
            }
        )
    return groups, failed["total"] - failed["shown"]


def _unfiled(db: Session, request: Request, owner_id: str | None) -> tuple[list[dict[str, Any]], int]:
    """Return the groups that could not be filed, one for each storage and cause."""
    delivery = build_delivery_list(db, request, owner_id)
    groups = []
    for destination in delivery["destinations"]:
        for cause in destination["causes"]:
            # A storage that was removed takes nothing any more, whatever its last answer was.
            known = bool(destination["label"])
            action = FILE_ACTIONS[cause["cause"]] if known else "open"
            if known and destination["paused"]:
                action = "connect"
            groups.append(
                {
                    "reason": f"file_{cause['cause']}" if known else "file_gone",
                    "action": action,
                    "destination": destination["key"],
                    "place": destination["label"] or "",
                    "letters": [{**one, "copies": [], "action": action} for one in cause["documents"]],
                    "together": [one["id"] for one in cause["documents"]] if action in ("file", "connect") else [],
                    "leave": "skip",
                }
            )
    return groups, delivery["total"] - delivery["shown"]


def failed_page(request: Request, db: Session) -> Response | None:
    """Return the list, or ``None`` for the classic page."""

    def build() -> dict[str, Any]:
        owner_id = get_current_owner_id(request)
        unread, more_unread = _unread(db, request, owner_id)
        unfiled, more_unfiled = _unfiled(db, request, owner_id)
        return {
            "groups": unread + unfiled,
            "left_out": more_unread + more_unfiled,
            "shown_at_once": SHOWN_AT_ONCE,
            "has_saved_passwords": bool(saved_passwords(db, owner_id)),
        }

    return render_next_page(request, "failed.html", build, db)
