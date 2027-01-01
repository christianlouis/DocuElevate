"""The papers everybody needs at some point, in one place (#2152): lease, insurance, tax ID, certificates.

They are letters the person has already, found by title and through the contracts. Nothing is stored beside them, no AI
looks at them, and nobody else's papers are shown: a letter has to lie with the person and may not be addressed to
somebody else. A number is only read from a letter when that letter names the person.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi import Request
from sqlalchemy import or_
from sqlalchemy.orm import Query, Session, load_only

from app.models import Contract, ContractDocument, FileRecord
from app.services import purchases
from app.utils.letter_search import lies_with
from app.utils.protection import clean_value, metadata_of
from app.utils.shelf import letters
from app.utils.tribe_people import Person, tribe_people

#: So many letters of one kind are shown, and so many rows are looked at for it.
MAX_SHOWN, MAX_ROWS = 6, 60


def tax_id(text: str) -> str:
    """Return the first tax ID in *text*, in groups, or an empty string. Its check digit has to be right."""
    for match in re.finditer(r"(?<!\d)([1-9]\d)[ ]?(\d{3})[ ]?(\d{3})[ ]?(\d{3})(?!\d)", text):
        digits = "".join(match.groups())
        product = 10
        for digit in digits[:-1]:
            total = (int(digit) + product) % 10 or 10
            product = total * 2 % 11
        if (11 - product) % 10 == int(digits[-1]) and len(set(digits[:10])) < 10:
            return " ".join(match.groups())
    return ""


def insurance_number(text: str) -> str:
    """Return the first pension insurance number in *text*, in groups, or an empty string."""
    for match in re.finditer(r"(?<!\w)(\d{2})[ ]?(\d{6})[ ]?([A-Z])[ ]?(\d{2})(\d)(?!\w)", text):
        area, birth, letter, serial, check = match.groups()
        digits = f"{area}{birth}{ord(letter) - 64:02}{serial}"
        weighed = (
            int(digit) * weight for digit, weight in zip(digits, (2, 1, 2, 5, 7, 1, 2, 1, 2, 1, 2, 1), strict=True)
        )
        if sum(sum(divmod(value, 10)) for value in weighed) % 10 == int(check):
            return f"{area} {birth} {letter} {serial}{check}"
    return ""


@dataclass(frozen=True)
class Kind:
    """A group of papers: how its letters are called, its contracts, and the number that stands in them."""

    key: str
    words: tuple[str, ...]
    title: re.Pattern[str]
    category: str = ""
    number: Callable[[str], str] | None = None


KINDS = (
    Kind(
        "lease",
        ("mietvertrag", "wohnungsgeber", "übergabeprotokoll", "lease", "tenancy"),
        re.compile(r"mietvertrag|wohnungsgeberbest|wohnungsübergabe|übergabeprotokoll|\blease\b|tenancy agreement", re.I),
        category="home",
    ),
    Kind(
        "insurance",
        ("versicherungsschein", "police", "policy", "versicherungspolice"),
        re.compile(r"versicherungsschein|police|insurance policy", re.I),
        category="insurance",
    ),
    Kind(
        "tax_id",
        ("identifikationsnummer", "steuer-id", "tax id"),
        re.compile(r"identifikationsnummer|steuer-?\s?id\b|tax id", re.I),
        number=tax_id,
    ),
    Kind(
        "social_security",
        ("sozialversicherungsausweis", "sozialversicherungsnummer", "versicherungsnummernachweis", "rentenversicherungsnummer", "social security"),
        re.compile(r"sozialversicherungs(ausweis|nummer)|versicherungsnummernachweis|rentenversicherungsnummer|social security", re.I),
        number=insurance_number,
    ),
    Kind(
        "certificates",
        ("urkunde", "zeugnis", "diplom", "gesellenbrief", "certificate"),
        re.compile(r"(geburts|heirats|ehe|lebenspartnerschafts|abstammungs|bachelor|master)-?urkunde|(?<!führungs)zeugnis(?!verweig)|diplom(urkunde|zeugnis)?\b|gesellenbrief|(birth|marriage|school|degree) certificate", re.I),
    ),
    Kind(
        "identity",
        ("personalausweis", "reisepass", "meldebescheinigung", "aufenthaltstitel", "passport"),
        re.compile(r"personalausweis|reisepass|meldebe(scheinigung|stätigung)|aufenthaltstitel|passport|identity card", re.I),
    ),
)  # fmt: skip


@dataclass
class Group:
    """The letters of one kind, newest first."""

    key: str
    letters: list[FileRecord] = field(default_factory=list)
    number: str = ""
    number_file: int | None = None


def _first(person: Person) -> str:
    return next(iter(person.name.split()), "").casefold()


def addressed_to(record: FileRecord, me: Person, others: list[Person]) -> bool | None:
    """Return whether the letter names the person as its recipient; ``None`` when it does not say."""
    words = set(re.findall(r"\w{3,}", str(clean_value(metadata_of(record).get("empfaenger")) or "").casefold()))
    if words and _first(me) in words:
        return True
    if any(_first(one) in words for one in others if len(_first(one)) > 2):
        return False
    return None


def _mine(db: Session, request: Request, me: Person) -> Query:
    query = letters(db.query(FileRecord), request)
    return query.filter(lies_with([me])) if me.user_id is not None else query


def _contracts(db: Session, owner_id: str | None, category: str) -> Query:
    owned = Contract.owner_id.is_(None) if owner_id is None else Contract.owner_id == owner_id
    return (
        db.query(ContractDocument.file_id)
        .join(Contract, Contract.id == ContractDocument.contract_id)
        .filter(owned, Contract.status == "active", Contract.category == category)
    )


def groups(db: Session, request: Request, owner_id: str | None) -> list[Group]:
    """Return every kind with the person's letters; a kind without any is empty."""
    me, *others = tribe_people(db, owner_id)
    found = []
    for kind in KINDS:
        named = or_(*(FileRecord.document_title.ilike(f"%{word}%") for word in kind.words))
        if kind.category:  # a policy may be called anything; its contract knows what it is
            named = or_(named, FileRecord.id.in_(_contracts(db, owner_id, kind.category)))
        rows = (
            _mine(db, request, me)
            .options(load_only(FileRecord.document_title, FileRecord.original_filename, FileRecord.ai_metadata, FileRecord.created_at))
            .filter(named)
            .order_by(FileRecord.id.desc())
            .limit(MAX_ROWS)
            .all()
        )  # fmt: skip
        group = Group(kind.key)
        for row in rows:
            title = str(row.document_title or row.original_filename or "")
            if (
                kind.title.search(title)
                and not purchases.is_receipt(row)
                and addressed_to(row, me, others) is not False
            ):
                group.letters.append(row)
        group.letters = group.letters[:MAX_SHOWN]
        if kind.number is not None:
            _with_number(group, kind, me, others)
        found.append(group)
    return found


def _with_number(group: Group, kind: Kind, me: Person, others: list[Person]) -> None:
    """Read the number from the newest letter that names the person."""
    for row in group.letters:
        if kind.number is None or not (addressed_to(row, me, others) or (me.user_id is None and not others)):
            continue
        number = kind.number(str(row.ocr_text or ""))
        if number:
            group.number, group.number_file = number, int(row.id)
            return
