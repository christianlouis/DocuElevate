"""Letters in somebody else's name (#2059): the wording, the power of attorney behind the letter, and its last day.

A sender may name the person it writes for and one document as proof. Whether that document covers the matter is for its
author to judge; DocuElevate only looks at the last day the author wrote down.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, LetterSender
from app.services import letter_enclosures
from app.services.letter_enclosures import Enclosure
from app.services.letter_pdf import LetterError
from app.utils.fact_reminders import REMINDER_HOUR, instance_now, language_of_owner, notify_owner
from app.utils.i18n import format_date, translate

logger = logging.getLogger(__name__)

#: How the letter puts it. It is German like the rest of the letter.
WORDS = {"representation": "in Vertretung von", "order": "im Auftrag von"}
#: So many days before the last day of a power of attorney its author hears about it.
REMIND_DAYS = 30


def behalf_of(row: LetterSender) -> dict[str, str] | None:
    """Return whom a sender writes for, as a letter keeps it."""
    name = str(row.on_behalf_of or "")
    return {"name": name, "manner": row.manner if row.manner in WORDS else "representation"} if name else None


def line_of(content: dict[str, Any]) -> str:
    """Return "in Vertretung von ..." for a letter in somebody else's name, else nothing."""
    behalf = content.get("behalf")
    return f"{WORDS[behalf['manner']]} {behalf['name']}" if behalf else ""


def _over(until: dt.date | None, today: dt.date | None) -> bool:
    return until is not None and until < (today or dt.date.today())


def expired(row: LetterSender | None, kept: Enclosure, today: dt.date | None = None) -> bool:
    """Whether an enclosure is a power of attorney whose last day is over. The sender knows a corrected day."""
    if "proof" not in kept:
        return False
    if row is not None and row.proof_file_id == kept["file_id"]:
        return _over(row.proof_until, today)
    return _over(dt.date.fromisoformat(kept["proof"]) if kept["proof"] else None, today)


def mark(row: LetterSender | None, kept: list[Enclosure]) -> list[Enclosure]:
    """Return the enclosures with the power of attorney of the sender marked by its last day."""
    if row is None or not row.on_behalf_of or row.proof_file_id is None:
        return kept
    until = row.proof_until.isoformat() if row.proof_until else ""
    return [{**one, "proof": until} if one["file_id"] == row.proof_file_id else one for one in kept]


def with_proof(
    db: Session, author: str, row: LetterSender | None, kept: list[Enclosure], today: dt.date | None = None
) -> list[Enclosure]:
    """Return the enclosures with the power of attorney of *row* instead of the one of another sender.

    One that is over, gone or cannot be printed is left out; :func:`state` says so on the page of the letter.
    """
    others = [one for one in kept if "proof" not in one]
    if row is None or not row.on_behalf_of or row.proof_file_id is None or _over(row.proof_until, today):
        return others
    others = [one for one in others if one["file_id"] != row.proof_file_id]
    if len(others) >= letter_enclosures.MOST:
        return others
    try:
        return mark(row, letter_enclosures.take(db, author, [(int(row.proof_file_id), None)])) + others
    except LetterError:
        return others


def state(row: LetterSender | None, content: dict[str, Any], today: dt.date | None = None) -> str:
    """Return what the page says about the power of attorney.

    ``attached``, ``expired``, ``none`` (the sender has no document) or ``left_out``. Empty for a letter in one's own name.
    """
    if not content.get("behalf"):
        return ""
    proofs = [one for one in content.get("enclosures") or [] if "proof" in one]
    if any(expired(row, one, today) for one in proofs) or (not proofs and row and _over(row.proof_until, today)):
        return "expired"
    if proofs:
        return "attached"
    return "none" if row is None or row.proof_file_id is None else "left_out"


# ---------------------------------------------------------------------------
# The reminder
# ---------------------------------------------------------------------------


def send_proof_reminders(db: Session, now: dt.datetime | None = None) -> int:
    """Tell each author once that a power of attorney ends soon. Safe to repeat. Returns how many were named."""
    local = instance_now(now)
    if local.hour < REMINDER_HOUR:
        return 0
    today = local.date()
    rows = (
        db.query(LetterSender)
        .join(FileRecord, FileRecord.id == LetterSender.proof_file_id)
        .filter(FileRecord.deleted_at.is_(None), LetterSender.on_behalf_of != "")
        .filter(LetterSender.proof_until >= today, LetterSender.proof_until <= today + dt.timedelta(days=REMIND_DAYS))
        .filter(LetterSender.proof_reminded.is_distinct_from(LetterSender.proof_until))
        .order_by(LetterSender.proof_until, LetterSender.id)
    )
    told = 0
    base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    for row in rows.all():
        try:
            owner_id = str(row.owner_id)
            locale = language_of_owner(db, owner_id)
            day = format_date(row.proof_until, locale or "en")
            notify_owner(
                db,
                owner_id,
                title=translate("proxy.remind_title", locale),
                detail=translate("proxy.remind_text", locale, name=row.on_behalf_of, date=day)
                + f"\n{base}/account/letters#senders",
                push_key="proxy.remind_push",
                count=1,
            )
        except Exception as exc:  # noqa: BLE001 - one author must not stop the others
            logger.warning("Reminder about a power of attorney failed (%s)", type(exc).__name__)
            continue
        row.proof_reminded = row.proof_until
        db.commit()
        told += 1
    return told
