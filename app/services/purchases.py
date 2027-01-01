"""Find the receipt when something breaks (#2153): what was bought, where, when, and how long the seller is liable.

The receipts are letters the person has already. A search looks through them; nothing is listed or stored beside them.

Sources, read on 2027-01-01:

* Two years from the day the thing was handed over (§ 438 (1) no. 3 BGB); for used things a seller can agree on one year.
  https://www.verbraucherzentrale.de/wissen/vertraege-reklamation/kundenrechte/gewaehrleistung-des-haendlers-5057
* In the first year the law assumes that the defect was there from the start (§ 477 (1) BGB), for animals six months.
* The buyer chooses between repair and replacement, and the seller pays for it (§ 439 BGB).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from fastapi import Request
from sqlalchemy.orm import Session, defer

from app.models import FileRecord
from app.utils.contract_terms import add_months
from app.utils.document_summary import build_document_summary
from app.utils.letter_search import find_letters
from app.utils.protection import clean_value, document_date, metadata_of
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import get_file_role

LAW = "https://www.verbraucherzentrale.de/wissen/vertraege-reklamation/kundenrechte/gewaehrleistung-des-haendlers-5057"
LIABLE_MONTHS, ASSUMED_MONTHS = 24, 12
MAX_PAGES = 3

_RECEIPT = re.compile(
    r"rechnung|invoice|quittung|receipt|kassenbon|kassenzettel|kaufbeleg|kaufvertrag|lieferschein|garantie|warranty",
    re.IGNORECASE,
)
#: Bills that have the word in them and are no purchase.
_NONE = re.compile(
    r"abrechnung|mahnung|gutschrift|strom|gas\b|mobilfunk|telefon|internet|versicherung|beitrag|miete|arzt|labor"
    r"|utility|insurance",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Purchase:
    """A receipt. The two days are missing when the receipt has no date."""

    file_id: int
    title: str
    shop: str
    amount: str
    bought: dt.date | None
    mine: bool

    @property
    def liable_until(self) -> dt.date | None:
        """The last day of the two years, counted from the date on the receipt: the earliest possible one."""
        return add_months(self.bought, LIABLE_MONTHS) if self.bought else None

    @property
    def assumed_until(self) -> dt.date | None:
        """Until then the seller has to show that the thing was fine."""
        return add_months(self.bought, ASSUMED_MONTHS) if self.bought else None


def is_receipt(record: FileRecord) -> bool:
    """Return whether a letter shows that something was bought."""
    metadata = metadata_of(record)
    kinds = [clean_value(metadata.get(key)) or "" for key in ("kommunikationsart", "document_type")]
    kind = " ".join(kinds)
    return bool(_RECEIPT.search(kind)) and not _NONE.search(f"{kinds[1]} {record.document_title or ''}")


def of_record(db: Session, record: FileRecord, owner_id: str | None) -> Purchase:
    """Return what a receipt says."""
    summary = build_document_summary(record)
    return Purchase(
        file_id=int(record.id),
        title=str(record.document_title or record.original_filename or ""),
        shop=str(summary["sender"] or ""),
        amount=str(summary["amount"] or ""),
        bought=document_date(record),
        mine=get_file_role(record, owner_id, db) == "owner",
    )


def find(db: Session, request: Request, owner_id: str | None, words: str) -> list[Purchase]:
    """Return the receipts with these words that the person may see, newest purchase first."""
    people = tribe_people(db, owner_id)
    ids: list[int] = []
    for page in range(1, MAX_PAGES + 1):
        result = find_letters(db, request, people, words, None, page)
        ids += [one.file_id for one in result.letters if result.page == page]
        if result.pages <= page:
            break
    rows = db.query(FileRecord).options(defer(FileRecord.ocr_text)).filter(FileRecord.id.in_(ids)).all()
    found = [of_record(db, row, owner_id) for row in rows if is_receipt(row)]
    return sorted(found, key=lambda one: (one.bought or dt.date.min, one.file_id), reverse=True)
