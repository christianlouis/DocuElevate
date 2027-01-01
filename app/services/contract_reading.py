"""Read the terms of a contract out of its letters, as a suggestion for the form (#2144).

Nothing is stored: the person sees every value with the sentence it comes from and takes it over, or not.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from sqlalchemy.orm import Session

from app.models import Contract, FileRecord
from app.services.reply_drafts import contract_letters
from app.utils import letter_details
from app.utils.contract_terms import MAX_NOTICE, MAX_TERM_MONTHS
from app.utils.protection import clean_value, metadata_of
from app.utils.reply_ai import without_basis

#: So many letters are read at most after one click.
MAX_READ = 3
_ABOUT = re.compile(
    r"kündig|laufzeit|vertragsbeginn|vertragsdauer|lieferbeginn|beginn|verlänger|unbefristet|unbestimmt|frist"
    r"|notice|term\b|terminat|renew|cancel",
    re.IGNORECASE,
)
_TELLING = re.compile(r"kündigungsfrist|laufzeit|notice period|minimum term|mit einer frist|gekündigt werden", re.I)
_CONTRACT = re.compile(r"vertrag|contract|police|policy|versicherungsschein|bestätigung|confirmation|tarif", re.I)

_TASK = """The letter below is about a contract of a private person. Find out when the contract can be left.

Answer with this JSON object. Use null for everything the letter does not say:
{"start_date": {"value": "YYYY-MM-DD", "quote": "..."},
 "term_months": {"value": 24, "quote": "..."},
 "notice": {"count": 1, "unit": "month", "quote": "..."},
 "renewal": {"months": 12, "quote": "..."}}

- start_date: the day the contract or the supply begins, not the date of the letter.
- term_months: the minimum term in months. 0 only when the letter says that the contract has no minimum term or runs \
for an unlimited time from the start.
- notice: how long before the end, or before leaving, the person has to cancel. unit is day, week or month.
- renewal: what happens when nobody cancels: by how many months the contract becomes longer each time, or 0 when it \
then runs on for an unlimited time.
- quote: the sentence or line with the value, copied letter by letter from the letter, at most 300 characters.
- Only what applies to the person, never the rights of the company."""

_WORDS = {
    "eine": 1, "einen": 1, "einem": 1, "einer": 1, "ein": 1, "zwei": 2, "drei": 3, "vier": 4, "fünf": 5, "sechs": 6,
    "sieben": 7, "acht": 8, "neun": 9, "zehn": 10, "elf": 11, "zwölf": 12, "vierzehn": 14, "achtzehn": 18,
    "vierundzwanzig": 24, "sechsunddreißig": 36, "one": 1, "two": 2, "three": 3, "four": 4, "six": 6, "twelve": 12,
    "fourteen": 14, "twenty-four": 24,
}  # fmt: skip
_SPAN = re.compile(
    r"(?<![\w.,])(\d{1,3}|" + "|".join(sorted(_WORDS, key=len, reverse=True)) + r")\s*-?\s*"
    r"(?:\([^)]{1,20}\)\s*)?(?:(?:weitere[nrsm]?|volle[nrsm]?|further|another)\s+)?"
    r"(tag|werktag|kalendertag|woche|monat|kalendermonat|jahr|day|week|month|year)",
    re.IGNORECASE,
)
_UNIT = {
    "tag": "day", "werktag": "day", "kalendertag": "day", "day": "day", "woche": "week", "week": "week",
    "monat": "month", "kalendermonat": "month", "month": "month", "jahr": "year", "year": "year",
}  # fmt: skip
_OPEN_END = re.compile(
    r"unbefristet|unbestimmte|jederzeit|(?:keine|ohne)\s+(?:mindest\w*|feste)|indefinite|no minimum|at any time", re.I
)


def spans(text: str) -> set[tuple[int, str]]:
    """Return every length of time in *text* as count and unit; years also as months."""
    found = set()
    for count, unit in _SPAN.findall(text):
        number = _WORDS.get(count.lower()) or int(count)
        found.add((number, _UNIT[unit.lower()]))
        if _UNIT[unit.lower()] == "year":
            found.add((number * 12, "month"))
    return found


def _whole(value: Any, most: int) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= most else None


def checked(answer: dict[str, Any], text: str) -> dict[str, dict[str, Any]]:
    """Return what the letter really says: ``start``, ``term``, ``notice`` and ``renewal``, each with its ``quote``."""

    def part(name: str) -> tuple[dict[str, Any], str]:
        one = answer.get(name)
        one = one if isinstance(one, dict) else {}
        return one, letter_details.quote_in(text, one.get("quote"))

    found: dict[str, dict[str, Any]] = {}
    one, quote = part("start_date")
    try:
        day = dt.date.fromisoformat(str(one.get("value") or ""))
    except ValueError:
        day = None
    if quote and day is not None and not without_basis(day.isoformat(), [quote]):
        found["start"] = {"date": day.isoformat(), "quote": quote}
    one, quote = part("term_months")
    months = _whole(one.get("value"), MAX_TERM_MONTHS)
    if quote and months is not None and ((months, "month") in spans(quote) or (not months and _OPEN_END.search(quote))):
        found["term"] = {"months": months, "quote": quote}
    one, quote = part("notice")
    count, unit = _whole(one.get("count"), MAX_NOTICE), str(one.get("unit") or "")
    if quote and count and (count, unit) in spans(quote) and unit in ("day", "week", "month"):
        found["notice"] = {"count": count, "unit": unit, "quote": quote}
    one, quote = part("renewal")
    months = _whole(one.get("months"), 120)
    if quote and months is not None and ((months, "month") in spans(quote) or (not months and _OPEN_END.search(quote))):
        found["renewal"] = {"months": months, "quote": quote}
    return found


def readable(db: Session, contract: Contract) -> list[FileRecord]:
    """Return the letters of the contract that the AI may read, those that most likely name the terms first."""

    def worth(record: FileRecord) -> tuple[bool, bool, int]:
        kind = f"{record.document_title or ''} {clean_value(metadata_of(record).get('document_type')) or ''}"
        return bool(_TELLING.search(str(record.ocr_text or ""))), bool(_CONTRACT.search(kind)), int(record.id)

    letters = [one for one in contract_letters(db, contract) if letter_details.possible(db, one)]
    letters = [one for one in letters if _ABOUT.search(str(one.ocr_text))]
    return sorted(letters, key=worth, reverse=True)[:MAX_READ]


def read(db: Session, contract: Contract) -> dict[str, Any] | None:
    """Return the terms from the first letter that names a notice period, else from the one that says most.

    Values of two letters are never mixed: they may be of two different agreements. ``None`` when no letter says
    anything. Raises what the provider raises.
    """
    best: dict[str, Any] | None = None
    for file_id in [int(one.id) for one in readable(db, contract)]:
        record = db.get(FileRecord, file_id)
        if record is None:
            continue
        text, title = str(record.ocr_text or ""), str(record.document_title or record.original_filename or "")
        found = checked(letter_details.ask(db, record, _TASK, letter_details.passages(text, _ABOUT)), text)
        if found and (best is None or len(found) > len(best["found"])):
            best = {"file_id": file_id, "title": title, "found": found}
        if "notice" in found:
            return {"file_id": file_id, "title": title, "found": found}
    return best
