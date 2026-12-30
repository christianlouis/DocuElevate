"""Receipts of a self-employed person: tell the metadata prompt that the owner runs a business.

Without that, a fuel receipt or a parking ticket looks like everyday shopping, gets no tax entry and is missing from
the package for the tax adviser.  The extra lines are added only for people who said that they are self-employed (in
the guided setup or in their context profile).  Only this fact and their name go into the prompt.
"""

from __future__ import annotations

import logging
import re

from sqlalchemy.orm import Session

from app.models import FileRecord, UserProfile

logger = logging.getLogger(__name__)

PROMPT_SECTION = (
    "- **Tax, self-employed reader**: The person this document belongs to is self-employed.{name} These rules win over "
    'the tax rule above. Add "purpose" ("business" or "private") to **tax**.\n'
    "  - Always relevant, purpose business, category travel: receipts and invoices for hotel, train, flight, taxi, "
    "parking and fuel.\n"
    "  - Always relevant, purpose business, category business_expense: business meals with a note about the guests, "
    "postage, office supplies, equipment, software, print and lab orders, phone and internet, rent of work rooms, "
    "business insurance, tax adviser, and credit notes for such purchases.\n"
    "  - Always relevant, purpose business, category business_income: an invoice this person wrote to a customer. "
    "Its sender is this person; it is never a business_expense.\n"
    "  - This also holds for small amounts, cash and other currencies.\n"
    "  - Not relevant: groceries, medicine, clothing, electricity at home, private insurance. Donations, repairs at "
    "home and other private tax matters keep their own category with purpose private.\n"
    '  - "amount_cents" is the total of the document including tax and tip, whether paid or not; leave it out only when '
    "it is not in EUR. A credit note and an invoice this person wrote are money they get: no payment_due fact for them.\n"
)


def runs_business(db: Session, owner_id: str | None) -> bool:
    """Did this person say that they are self-employed?"""
    if not owner_id:
        return False
    from app.services.setup_interview import load_answers
    from app.utils.context_profile import get_profile

    context = get_profile(db, owner_id)
    if context is not None and context.has_business:
        return True
    answers = load_answers(db.query(UserProfile).filter(UserProfile.user_id == owner_id).first())
    return bool(answers and answers.self_employed)


def _name_sentence(db: Session, owner_id: str | None) -> str:
    """The person's own name, so that an invoice they wrote can be told from one they got."""
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
    name = " ".join(re.sub(r"[^\w .,&'-]", " ", str((profile and profile.display_name) or "")).split())[:80]
    return f" Their name: {name}." if name and "@" not in str(profile.display_name) else ""


def prompt_section_for_file_id(file_id: int | None) -> str:
    """Prompt text for a document id; never raises."""
    if file_id is None:
        return ""
    try:
        from app.database import SessionLocal

        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            owner = str(record.owner_id) if record is not None and record.owner_id else None
            if not runs_business(db, owner):
                return ""
            return PROMPT_SECTION.format(name=_name_sentence(db, owner))
    except Exception as exc:  # noqa: BLE001 - only a hint; extraction goes on without it
        logger.warning("Could not read the business setting for file %s (%s)", file_id, type(exc).__name__)
        return ""
