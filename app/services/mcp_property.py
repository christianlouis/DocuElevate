"""MCP tool that collects the documents of one property address and one billing year (#1560).

A full-text search for "Example Street 12" also finds Example Street 14 and every page with a "12" on it, and a
statement for one year is mostly dated in the next.  This tool therefore reads the address and the billing period
in the text itself.  It never decides in silence: a document that names several house numbers, none at all or
another period is returned as ``unclear`` with the reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from app.config import settings
from app.models import FileRecord
from app.services import mcp_tools
from app.utils.meilisearch_client import MAX_ID_HITS, search_document_ids

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})
_ADDRESS_RE = re.compile(r"^\s*(?P<street>\D*?[^\W\d]\D*?)[\s,]*(?:nr\.?\s*)?(?P<number>\d{1,4}\s?[a-z]?)\s*$", re.I)
_STREET_WORD_RE = re.compile(r"str(?:asse|\.)?$")
_ONE_NUMBER = r"\d{1,4}(?:\s?[a-z])?(?!\w)"
#: What may follow a street name: "12", "Nr. 12 a", "12-16", "12 und 14", "12/14".
_NUMBERS_RE = re.compile(rf"\s*,?\s*(?:nr\.?\s*)?({_ONE_NUMBER}(?:\s*(?:[-–/+&]|und|u\.|bis)\s*{_ONE_NUMBER})*)")
_DATE = r"(\d{1,2})\s?\.\s?(\d{1,2})\s?\.\s?(\d{4}|\d{2})(?!\d)"
_PERIOD_RE = re.compile(rf"{_DATE}\s*(?:-|–|—|bis(?:\s+zum)?|to)\s*{_DATE}", re.I)
_LOAD_BATCH = 200


def _normal(text: str) -> str:
    """Lower case, "ß" as "ss" and umlauts written out, so that all spellings of a street become one."""
    return text.casefold().translate(_UMLAUTS)


@dataclass(frozen=True)
class Address:
    """A street and a house number as the user wrote them."""

    street: str
    number: str

    @classmethod
    def parse(cls, value: str) -> Address:
        """Split "Example Street 12a" into its parts."""
        match = _ADDRESS_RE.match(value)
        if not match:
            raise ToolError(f"Give a street and a house number, for example 'Example Street 12', not '{value}'")
        return cls(match["street"].strip(" ,"), re.sub(r"\s", "", match["number"].lower()))

    @property
    def key(self) -> str:
        """The street name without spaces and with "str" for every spelling of "Straße"."""
        return _STREET_WORD_RE.sub("str", re.sub(r"[\s\-]", "", _normal(self.street)))

    def pattern(self) -> re.Pattern[str]:
        """Match the street in normalised text, with or without spaces and hyphens."""
        key = self.key
        suffix = ""
        if key.endswith("str") and len(key) > 3:
            key, suffix = key[:-3], r"[\s\-]*str(?:asse|\.)?"
        letters = re.sub(r"[\s\-]+", " ", re.sub(r"[\s\-]*str(?:asse|\.)?$", "", _normal(self.street)) or key)
        body = r"[\s\-]*".join(re.escape(word) for word in letters.split())
        return re.compile(rf"(?<!\w){body}{suffix}(?![a-z])")


@dataclass
class AddressFound:
    """What a text says about one street."""

    street: bool = False
    #: Only a similar name was found (scan error, or a typo in the question).
    similar: bool = False
    numbers: set[str] = field(default_factory=set)


def _house_numbers(text: str) -> set[str]:
    """Return the house numbers at the start of *text*; "12-16" gives 12, 14 and 16."""
    match = _NUMBERS_RE.match(text)
    if not match:
        return set()
    found = [re.sub(r"\s", "", number) for number in re.findall(_ONE_NUMBER, match[1])]
    numbers = set(found)
    if len(found) == 2 and all(n.isdigit() for n in found) and re.search(r"[-–]|bis", match[1]):
        first, last = (int(n) for n in found)
        if first < last <= first + 40:
            numbers |= {str(n) for n in range(first, last, 2 if (last - first) % 2 == 0 else 1)}
    return numbers


def find_address(text: str, address: Address) -> AddressFound:
    """Look for the street of *address* in normalised *text* and collect the house numbers behind it."""
    result = AddressFound()
    for match in address.pattern().finditer(text):
        result.street = True
        result.numbers |= _house_numbers(text[match.end() : match.end() + 60])
    if result.street:
        return result
    key = address.key
    for match in re.finditer(r"[a-z]{4,}(?:[ \-]?str(?:asse|\.)?(?![a-z]))?\.?", text):
        word = _STREET_WORD_RE.sub("str", re.sub(r"[\s\-]", "", match[0]))
        if word[0] != key[0] or abs(len(word) - len(key)) > 2 or word.endswith("str") != key.endswith("str"):
            continue
        if SequenceMatcher(None, word, key).ratio() >= 0.85:
            result.street = result.similar = True
            result.numbers |= _house_numbers(text[match.end() : match.end() + 60])
    return result


def _day(day: str, month: str, year: str) -> date | None:
    try:
        return date(int(year) + (2000 if len(year) == 2 else 0), int(month), int(day))
    except ValueError:
        return None


def billing_periods(text: str) -> list[tuple[date, date]]:
    """Return the periods "01.01.2025 - 31.12.2025" in a text, longest first, without duplicates."""
    periods = set()
    for match in _PERIOD_RE.finditer(text):
        start, end = _day(*match.groups()[:3]), _day(*match.groups()[3:])
        if start and end and start < end and (end - start).days <= 800:
            periods.add((start, end))
    return sorted(periods, key=lambda p: (p[0] - p[1], p[0]))


def year_match(text: str, dated: date | None, year: int) -> tuple[str | None, list[str]]:
    """Say why a document belongs to *year*, and what speaks against it.

    The first value is ``billing_period``, ``document_date``, ``mentioned`` or ``None`` (not about that year).
    """
    periods = billing_periods(text)
    if any(start.year <= year <= end.year for start, end in periods):
        return "billing_period", []
    named = (
        rf"(?:zeitraum|abrechnungsjahr|kalenderjahr|jahr|fuer|period|year|for)\W{{0,3}}(?:das\s+jahr\s+)?{year}(?!\d)"
    )
    if re.search(named, text):
        return "billing_period", []
    if dated and dated.year == year:
        return "document_date", (["other_billing_period"] if periods else [])
    if re.search(rf"(?<!\d){year}(?!\d)|\d\.{year % 100:02d}(?!\d)", text):
        return "mentioned", ["year_only_mentioned"]
    return None, []


def _number_status(found: AddressFound, number: str) -> tuple[bool, list[str]]:
    """Return whether the document can belong to the house number, and the reasons for doubt."""
    reasons = ["similar_street_name"] if found.similar else []
    if not found.numbers:
        return True, [*reasons, "no_house_number"]
    if number in found.numbers:
        return True, reasons + (["several_house_numbers"] if len(found.numbers) > 1 else [])
    digits = re.sub(r"\D", "", number)
    if any(re.sub(r"\D", "", other) == digits for other in found.numbers):
        return True, [*reasons, "different_house_number_suffix"]
    return False, reasons


def _all_hits(query: str, ids: list[int]) -> set[int]:
    """Return every match, also when there are more than one search can return."""
    found = search_document_ids(query, ids)
    if found is None:
        raise ToolError("The search service does not answer at the moment; try again later")
    if len(found) < MAX_ID_HITS or len(ids) <= MAX_ID_HITS:
        return {hit[0] for hit in found}
    middle = len(ids) // 2
    return _all_hits(query, ids[:middle]) | _all_hits(query, ids[middle:])


def _candidates(street: str, ids: list[int]) -> list[int]:
    """Search the street in every spelling. Names of several words count as a phrase, single words allow typos."""
    found: set[int] = set()
    for variant in mcp_tools.query_variants(street):
        words = re.sub(r"[\"\-]", " ", variant).split()
        found |= _all_hits(f'"{" ".join(words)}"' if len(words) > 1 else words[0], ids)
    return sorted(found)


def find_property_documents(
    address: Annotated[str, Field(max_length=200, description="One address: street and house number, without town")],
    year: Annotated[int, Field(ge=1990, le=2100, description="The billing year the documents are about")],
    other_addresses: Annotated[
        list[str] | None,
        Field(max_length=30, description="The user's other properties; documents that also name one are 'unclear'"),
    ] = None,
    limit: Annotated[int, Field(ge=1, le=mcp_tools.MAX_PAGE)] = 50,
    offset: Annotated[int, Field(ge=0, description="Use next_offset of the previous answer")] = 0,
) -> dict[str, Any]:
    """Collect all documents that name one property address and are about one billing year.

    Use it once per address, for example for a service charge statement. The house number is matched exactly, and
    the billing period in the text counts, so bills dated in the next year are included. status is "assigned" or
    "unclear"; show unclear documents to the user with their reasons instead of assigning them. Bills that only
    carry a customer, meter or contract number do not name the address: search those numbers with find_documents.
    """
    with mcp_tools._caller("find_property_documents") as caller:
        if not settings.enable_search:
            raise ToolError("Full-text search is switched off on this installation")
        wanted = Address.parse(address)
        others = [other for other in map(Address.parse, other_addresses or []) if other != wanted]
        documents = mcp_tools._documents(caller)
        candidates = _candidates(wanted.street, list(documents))
        entries: list[tuple[bool, date, int, dict[str, Any]]] = []
        other_number = other_year = 0
        for start in range(0, len(candidates), _LOAD_BATCH):
            batch = candidates[start : start + _LOAD_BATCH]
            rows = caller.db.query(FileRecord.id, FileRecord.ocr_text).filter(FileRecord.id.in_(batch))
            for file_id, raw in rows:
                document = documents[file_id]
                text = _normal(raw or "")
                found = find_address(text, wanted)
                if not found.street:
                    continue
                possible, reasons = _number_status(found, wanted.number)
                if not possible:
                    other_number += 1
                    continue
                about, doubts = year_match(text, document.day, year)
                if about is None:
                    other_year += 1
                    continue
                reasons += doubts
                for other in others:
                    if other.key != wanted.key and other.number in find_address(text, other).numbers:
                        reasons.append("names_another_property")
                        break
                entry = document.header(details=caller.full_text)
                entry |= {"status": "unclear" if reasons else "assigned", "reasons": reasons, "year_match": about}
                if caller.full_text and document.ai_allowed:
                    entry["house_numbers"] = sorted(found.numbers)
                    entry["billing_periods"] = [
                        f"{a.isoformat()}/{b.isoformat()}" for a, b in billing_periods(text)[:3]
                    ]
                entries.append((bool(reasons), document.day or date.min, file_id, entry))
        entries.sort(key=lambda item: item[:3])
        page = [entry for *_key, entry in entries[offset : offset + limit]]
        end = offset + len(page)
        unclear = sum(1 for item in entries if item[0])
        return {
            "address": f"{wanted.street} {wanted.number}",
            "year": year,
            "total": len(entries),
            "assigned": len(entries) - unclear,
            "unclear": unclear,
            "left_out": {"other_house_number": other_number, "other_year": other_year},
            "next_offset": end if end < len(entries) else None,
            "documents": page,
        }
