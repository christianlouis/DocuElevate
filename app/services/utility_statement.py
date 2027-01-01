"""Help with the yearly statement of utility costs for a rented flat (#2145).

It recognises the statement by its title, works out the two days that matter, compares the items with the year before
and points at items that usually do not belong in it. It explains the law and links it; it decides nothing.

Sources, read on 2027-01-01:

* The statement has to arrive by the end of the twelfth month after its period, otherwise the landlord can usually ask
  for no more money; objections are possible until the end of the twelfth month after it arrived (§ 556 (3) BGB).
* The tenant may look at the receipts, also in electronic form (§ 556 (4) BGB).
* Costs of administration and of repairs are no utility costs (§ 1 (2) BetrKV).
"""

from __future__ import annotations

import datetime as dt
import difflib
import json
import re
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import FileRecord
from app.services.matters import counterparty_of
from app.utils import letter_details
from app.utils.contract_terms import add_months
from app.utils.contracts import provider_key
from app.utils.protection import clean_value, document_date, metadata_of
from app.utils.reply_ai import without_basis

LAW = "https://www.gesetze-im-internet.de/bgb/__556.html"
LAW_COSTS = "https://www.gesetze-im-internet.de/betrkv/__1.html"
#: Where the items that were read are kept: inside the metadata of the letter, so they go when the letter goes.
KEY = "statement"
MAX_ITEMS = 40

_TITLE = re.compile(
    r"(betriebs|neben|heiz)[- ]?(und[- ](betriebs|neben|heiz)[- ]?)?kosten-?\s?abrechnung"
    r"|abrechnung\s+(ihrer|der|über die)?\s*(betriebs|neben|heiz)[- ]?kosten|utility (costs? )?statement"
    r"|service charge statement",
    re.IGNORECASE,
)
#: The statement of an owners' association goes to owners and follows other rules.
_OWNERS = re.compile(r"hausgeld|wohngeld|eigentümer|\bweg\b", re.IGNORECASE)
_DAY = r"(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})?"
_PERIOD = re.compile(rf"(?<!\d){_DAY}\s*(?:-|–|—|bis(?:\s+zum)?)\s*{_DAY}(?!\d)")
_AMOUNT = re.compile(r"(?<![\d.,])(\d{1,3}(?:[. ]\d{3})+|\d+),(\d{2})(?![\d,])")
_NOT_ALLOWED = re.compile(
    r"verwaltung|instandhaltung|instandsetzung|reparatur|rücklage|bankgebühr|kontoführung|porto", re.IGNORECASE
)
_ABOUT = re.compile(r"\d,\d{2}|abrechnungszeitraum|vorauszahlung|nachzahlung|guthaben", re.IGNORECASE)

_TASK = """The letter below is the yearly statement of utility costs for a rented flat. List what the tenant has to pay.

Answer with this JSON object. Use null for everything the letter does not say:
{"period": {"from": "YYYY-MM-DD", "to": "YYYY-MM-DD"},
 "items": [{"name": "Grundsteuer", "share": "123,45"}],
 "total": "1.234,56", "advance": "1.200,00", "extra": "34,56", "credit": null}

- items: every kind of cost with the share of this tenant, not the amount for the whole building. Take no sums.
- total: the sum of the tenant's shares. advance: what the tenant paid in advance in the period.
- extra: what the tenant still has to pay. credit: what the tenant gets back. Only one of the two.
- Copy names and amounts exactly as they are printed."""


def is_statement(record: FileRecord) -> bool:
    """Return whether the letter is a statement of utility costs for a tenant, by its title and kind."""
    metadata = metadata_of(record)
    kind = clean_value(metadata.get("document_type")) or ""
    title = f"{record.document_title or ''} {kind} {record.original_filename or ''}".replace("_", " ")
    return bool(_TITLE.search(title)) and not _OWNERS.search(title)


def _date(day: str, month: str, year: str) -> dt.date | None:
    try:
        return dt.date(int(year), int(month), int(day))
    except ValueError:
        return None


def period_in(text: str) -> tuple[dt.date, dt.date] | None:
    """Return the first span of six to twelve months in *text*: the period of the statement."""
    for match in _PERIOD.finditer(text):
        day, month, year, last_day, last_month, last_year = match.groups()
        if not last_year:
            continue
        first, last = _date(day, month, year or last_year), _date(last_day, last_month, last_year)
        if first and last and add_months(first, 6) <= last < add_months(first, 12):
            return first, last
    return None


def days(period: tuple[dt.date, dt.date] | None, letter_day: dt.date | None) -> dict[str, Any]:
    """Return ``due``: until when it had to arrive, ``late``, and ``object_by``: until when to object.

    Nobody knows for sure when a letter arrived. So the days count from the date on it, which is the earliest
    possible one. Without that date there is no day.
    """
    due = add_months(period[1] + dt.timedelta(days=1), 12) - dt.timedelta(days=1) if period else None
    return {
        "due": due,
        "late": bool(due and letter_day and letter_day > due),
        "object_by": add_months(letter_day, 12) if letter_day else None,
    }


def _amounts(text: str) -> set[int]:
    return {int(re.sub(r"\D", "", whole)) * 100 + int(cents) for whole, cents in _AMOUNT.findall(text)}


def _cents(value: Any, known: set[int]) -> int | None:
    """Return a printed amount in cents when it stands in the letter."""
    found = _amounts(str(value or "").replace("€", " ").replace("EUR", " "))
    return found.pop() if len(found) == 1 and found <= known else None


def _key(name: str) -> str:
    return re.sub(r"[^a-zäöüß]", "", name.lower())


def checked(answer: dict[str, Any], text: str) -> dict[str, Any]:
    """Return what the letter really says: names and amounts that do not stand in it are left out."""
    known, words = _amounts(text), _key(text)
    items: list[dict[str, Any]] = []
    for one in answer.get("items") if isinstance(answer.get("items"), list) else []:
        name = " ".join(str(one.get("name") or "").split())[:80] if isinstance(one, dict) else ""
        cents = _cents(one.get("share"), known) if name else None
        if cents is not None and _key(name) and _key(name) in words:
            items.append({"name": name, "cents": cents})
    found: dict[str, Any] = {"items": items[:MAX_ITEMS]}
    for name in ("total", "advance", "extra", "credit"):
        cents = _cents(answer.get(name), known)
        if cents is not None:
            found[name] = cents
    period = answer.get("period")
    if isinstance(period, dict):
        try:
            span = [dt.date.fromisoformat(str(period.get(name))) for name in ("from", "to")]
        except ValueError:
            span = []
        if span and span[0] < span[1] and not without_basis(" ".join(map(str, span)), [text]):
            found["period"] = [str(one) for one in span]
    return found


def stored(record: FileRecord) -> dict[str, Any] | None:
    """Return what was read from the letter before."""
    value = metadata_of(record).get(KEY)
    return value if isinstance(value, dict) and isinstance(value.get("items"), list) else None


def read(db: Session, record: FileRecord) -> bool:
    """Read the items of a statement and keep them with the letter; commits. Returns whether there are any.

    The caller checks :func:`app.utils.letter_details.possible`. Raises what the provider raises.
    """
    file_id, text = int(record.id), str(record.ocr_text or "")
    found = checked(letter_details.ask(db, record, _TASK, letter_details.passages(text, _ABOUT, 1)), text)
    if not found["items"]:
        return False
    db.expire_all()
    fresh = db.query(FileRecord).filter(FileRecord.id == file_id).with_for_update().one_or_none()
    if fresh is None:
        return False
    fresh.ai_metadata = json.dumps({**metadata_of(fresh), KEY: found}, ensure_ascii=False)
    db.commit()
    return True


def span_of(record: FileRecord) -> tuple[dt.date, dt.date] | None:
    """Return the period of a statement, from its text or from what was read."""
    span = period_in(str(record.ocr_text or ""))
    if span is None and (known := (stored(record) or {}).get("period")):
        span = dt.date.fromisoformat(known[0]), dt.date.fromisoformat(known[1])
    return span


def before(db: Session, record: FileRecord) -> FileRecord | None:
    """Return the statement of the same sender for the year before, from the same person's letters."""
    span, party = span_of(record), provider_key(counterparty_of(metadata_of(record)))
    if span is None or not party:
        return None
    owned = FileRecord.owner_id.is_(None) if record.owner_id is None else FileRecord.owner_id == record.owner_id
    rows = (
        db.query(FileRecord)
        .filter(owned, FileRecord.id != record.id, FileRecord.deleted_at.is_(None))
        .filter(FileRecord.is_duplicate.is_(False), FileRecord.superseded_by_id.is_(None))
        .filter(or_(*(FileRecord.document_title.ilike(f"%{word}%") for word in ("kosten%abrechnung", "abrechnung%kosten", "statement"))))
        .order_by(FileRecord.id.desc())
        .limit(60)
    )  # fmt: skip
    for one in rows:
        if not is_statement(one) or provider_key(counterparty_of(metadata_of(one))) != party:
            continue
        other = span_of(one)
        if other and abs((span[0] - other[1]).days) <= 31:
            return one
    return None


def compare(now: dict[str, Any], earlier: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return the items with the amount of the year before, the largest first, and whether they belong in there."""
    old = {_key(one["name"]): int(one["cents"]) for one in (earlier or {}).get("items", [])}
    rows = []
    for one in now["items"]:
        near = difflib.get_close_matches(_key(one["name"]), old, n=1, cutoff=0.85)
        rows.append(
            {
                "name": one["name"],
                "cents": int(one["cents"]),
                "before": old.pop(near[0]) if near else None,
                "odd": bool(_NOT_ALLOWED.search(one["name"])),
            }
        )
    return sorted(rows, key=lambda row: -row["cents"])


def sums(now: dict[str, Any]) -> dict[str, Any]:
    """Return the sums on the letter and ``wrong`` when they do not fit together.

    ``wrong`` is ``balance`` when costs minus advance are not what the letter asks for, and ``items`` when the items
    that were read add up to more than the total. Items that add up to less may just not have been read.
    """
    total, advance = now.get("total"), now.get("advance")
    balance = now["extra"] if "extra" in now else -now["credit"] if "credit" in now else None
    wrong = ""
    if None not in (total, advance, balance) and abs(total - advance - balance) > 2:
        wrong = "balance"
    elif total is not None and sum(one["cents"] for one in now["items"]) > total + 2:
        wrong = "items"
    return {"total": total, "advance": advance, "balance": balance, "wrong": wrong}


def letter_day(record: FileRecord) -> dt.date | None:
    """Return the date on the letter, never the day it was scanned."""
    return document_date(record)
