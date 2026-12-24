"""Financial accounts learned from filed statements (#1629).

Detection needs no AI call: a document the extraction already classified as a statement is read for its own
IBAN (or masked card number) in the OCR text, and statements with the same number are grouped into one account.
Numbers are stored encrypted, matched by a keyed hash and shown only as the last four characters.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.utils.encryption import encrypt_value
from app.utils.learned_identifiers import digest
from app.utils.metadata_prompt import filename_date

logger = logging.getLogger(__name__)

KINDS = ("current", "savings", "credit_card", "depot", "loan", "payment_service")
RHYTHMS = ("monthly", "quarterly", "yearly", "none")
PURPOSES = ("private", "business", "rental")
STATUSES = ("suggested", "confirmed", "ignored")
MAX_DETECT = 2000
HEAD_CHARS = 3000

_STATEMENT_TYPES = (
    "kontoauszug",
    "statement",
    "kreditkartenabrechnung",
    "kreditkartenauszug",
    "depotauszug",
    "finanzstatus",
    "rechnungsabschluss",
)
_IBAN = re.compile(r"\b([A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?)\b")
#: A German IBAN from a scan, where 0 was read as O or 1 as I. The checksum decides whether it is one.
_IBAN_SCANNED = re.compile(r"\b(DE[0-9OQDILSB]{2}(?: ?[0-9OQDILSB]{4}){4} ?[0-9OQDILSB]{2})\b")
_READ_AS_LETTER = str.maketrans("OQDILSB", "0001158")
#: "vom 01.11.2026 bis 30.11.2026" in the header says which month the statement is about.
_PERIOD = re.compile(
    r"(?:vom|von|from)?\s*\d{1,2}\.\d{1,2}\.\d{2,4}\s*(?:bis|-|–|to)\s*(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})\b",
    re.IGNORECASE,
)
#: A statement dated on the first days of a month is about the month before.
EARLY_DAYS = 5
SOURCES_FILE = Path(__file__).resolve().parent.parent / "data" / "statement_sources.json"
_AMEX = re.compile(r"\b[X*•\d]{4}-[X*•\d]{6}-[X*•\d]?(\d{4})\b")
_CARD = re.compile(r"(?<![A-Z0-9*•])(?:\d{4}|[X*•]{4})[ -]?(?:[X*•\d]{4}[ -]?){2}(\d{4})\b")
_KIND_WORDS = (
    ("credit_card", ("kreditkarte", "credit card", "visa", "mastercard", "american express", "amex")),
    ("depot", ("depot", "wertpapier", "securities account")),
    ("loan", ("darlehen", "kreditvertrag", "baufinanzierung", "tilgung", "loan")),
    ("savings", ("tagesgeld", "sparkonto", "festgeld", "savings")),
    ("payment_service", ("paypal", "klarna", "revolut", "wise ")),
)
_BUSINESS_WORDS = re.compile(
    r"gesch(?:ä|ae)fts(?:giro)?konto|firmenkonto|business\s+(?:account|konto|giro)", re.IGNORECASE
)


@dataclass
class Proposal:
    """One account found in the documents, with the documents and months that belong to it."""

    key: str
    institution: str | None
    kind: str
    number: str | None
    last4: str | None
    files: list[tuple[int, str | None]] = field(default_factory=list)
    purpose: str = "private"

    def as_dict(self) -> dict[str, Any]:
        """Return the proposal without the full number."""
        months = sorted({m for _, m in self.files if m})
        return {
            "institution": self.institution,
            "kind": self.kind,
            "purpose": self.purpose,
            "number_masked": mask(self.last4),
            "documents": len(self.files),
            "months": months,
        }


def mask(last4: str | None) -> str | None:
    """Return ``•••• 1234`` for the last four characters, or None."""
    return f"•••• {last4}" if last4 else None


def _metadata(record: Any) -> dict[str, Any]:
    try:
        data = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_statement(metadata: dict[str, Any]) -> bool:
    """Return whether the extraction classified the document as an account or card statement."""
    if str(metadata.get("kommunikationsart") or "").strip().lower() == "kontoauszug":
        return True
    doc_type = str(metadata.get("document_type") or "").lower()
    return any(word in doc_type for word in _STATEMENT_TYPES)


def _iban_valid(value: str) -> bool:
    if not 15 <= len(value) <= 34:
        return False
    digits = "".join(str(int(ch, 36)) for ch in value[4:] + value[:4])
    return int(digits) % 97 == 1


def _scanned_iban(value: str) -> str:
    """Undo what text recognition does to a German IBAN: after the country code it has only digits."""
    return value[:2] + value[2:].translate(_READ_AS_LETTER) if value.startswith("DE") else value


def own_iban(text: str) -> str | None:
    """Return the statement's own IBAN: one labelled "IBAN" in the header, else the most frequent valid one."""
    upper = text.upper()
    found: list[tuple[int, str]] = []
    for match in [*_IBAN.finditer(upper), *_IBAN_SCANNED.finditer(upper)]:
        value = _scanned_iban(re.sub(r"[^A-Z0-9]", "", match.group(1)))
        if _iban_valid(value) and (match.start(), value) not in found:
            found.append((match.start(), value))
    if not found:
        return None
    for start, value in found:
        if start < HEAD_CHARS and "IBAN" in upper[max(0, start - 25) : start]:
            return value
    counts = Counter(value for _, value in found)
    best = max(counts.values())
    return next(value for _, value in found if counts[value] == best)


def card_last4(text: str) -> str | None:
    """Return the last four digits of a masked card number in the header, or None."""
    # The groups of an IBAN look like a card number, also when a scan is too poor for the IBAN itself.
    head = _IBAN_SCANNED.sub(" ", text[:HEAD_CHARS].upper())
    match = _CARD.search(head) or _AMEX.search(head)
    return match.group(1) if match else None


def guess_kind(text: str, metadata: dict[str, Any]) -> str:
    """Return the account kind from words in the header and the document type; ``current`` by default."""
    haystack = " ".join(
        [text[:HEAD_CHARS], str(metadata.get("document_type") or ""), str(metadata.get("title") or "")]
    ).lower()
    for kind, words in _KIND_WORDS:
        if any(word in haystack for word in words):
            return kind
    return "current"


def guess_purpose(text: str) -> str:
    """Return ``business`` when the header calls the account a business account, else ``private``."""
    return "business" if _BUSINESS_WORDS.search(text[:HEAD_CHARS]) else "private"


def _month_of(year: int, month: int, day: int) -> str:
    """Return ``YYYY-MM``; the first days of a month count for the month before."""
    if day <= EARLY_DAYS:
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return f"{year:04d}-{month:02d}"


def statement_month(record: Any, metadata: dict[str, Any]) -> str | None:
    """Return ``YYYY-MM`` the statement is about: the end of its printed period, the document date, or the intake."""
    match = _PERIOD.search(str(getattr(record, "ocr_text", None) or "")[:HEAD_CHARS])
    if match:
        day, month, year = int(match[1]), int(match[2]), int(match[3]) + (2000 if len(match[3]) == 2 else 0)
        if 1 <= month <= 12 and 1990 <= year <= 2100:
            return _month_of(year, month, day)
    found = filename_date(str(metadata.get("filename") or ""))
    if found:
        return _month_of(int(found[:4]), int(found[5:7]), int(found[8:10]))
    created = getattr(record, "created_at", None)
    return created.strftime("%Y-%m") if isinstance(created, datetime) else None


def institution_of(metadata: dict[str, Any]) -> str | None:
    """Return the issuing institution from the extraction (correspondent, else sender)."""
    for key in ("correspondent", "absender"):
        value = " ".join(str(metadata.get(key) or "").split())
        if value and value.lower() not in ("unknown", "unbekannt"):
            return value[:200]
    return None


def detect(records: list[Any]) -> list[Proposal]:
    """Group statements by their own account number; statements without a number are skipped."""
    proposals: dict[str, Proposal] = {}
    for record in records:
        metadata = _metadata(record)
        if not is_statement(metadata):
            continue
        text = str(getattr(record, "ocr_text", None) or "")
        institution = institution_of(metadata)
        kind = guess_kind(text, metadata)
        # A card statement often names the settlement account's IBAN: the masked card number wins there.
        card = card_last4(text) if kind == "credit_card" else None
        iban = None if card else own_iban(text)
        if iban:
            key, number, last4 = digest("account", iban), iban, iban[-4:]
        else:
            last4 = card or card_last4(text)
            if not last4 or not institution:
                continue
            # A masked card has no full number: institution and last four digits identify it.
            key, number = digest("card", f"{institution.lower()}:{last4}"), None
            kind = "credit_card" if kind == "current" else kind
        proposal = proposals.setdefault(key, Proposal(key, institution, kind, number, last4))
        if guess_purpose(text) == "business":
            proposal.purpose = "business"
        proposal.files.append((int(record.id), statement_month(record, metadata)))
    return list(proposals.values())


def candidate_files(db: Session, owner_id: str, days: int) -> list[Any]:
    """Return the owner's own documents of the last *days* days (intake date) that have OCR text."""
    from app.models import FileRecord

    since = datetime.now(timezone.utc) - timedelta(days=days)
    return (
        db.query(FileRecord)
        .filter(
            FileRecord.owner_id == owner_id,
            FileRecord.is_duplicate.is_(False),
            FileRecord.created_at >= since,
            FileRecord.ocr_text.isnot(None),
            FileRecord.ai_metadata.isnot(None),
        )
        .order_by(FileRecord.id.desc())
        .limit(MAX_DETECT)
        .all()
    )


def apply_proposals(db: Session, owner_id: str, proposals: list[Proposal]) -> dict[str, int]:
    """Store proposals as suggested accounts and link their documents; keep the status of known accounts.

    Idempotent: an account with the same number is reused, a document already linked keeps its account.
    """
    from app.models import FinancialAccount, FinancialAccountDocument

    created = linked = 0
    for proposal in proposals:
        account = (
            db.query(FinancialAccount)
            .filter(FinancialAccount.owner_id == owner_id, FinancialAccount.number_hash == proposal.key)
            .first()
        )
        if account is None:
            account = FinancialAccount(
                owner_id=owner_id,
                institution=proposal.institution,
                kind=proposal.kind,
                purpose=proposal.purpose,
                number_encrypted=encrypt_value(proposal.number) if proposal.number else None,
                number_hash=proposal.key,
                number_last4=proposal.last4,
                status="suggested",
            )
            db.add(account)
            db.flush()
            created += 1
        for file_id, month in proposal.files:
            exists = db.query(FinancialAccountDocument).filter(FinancialAccountDocument.file_id == file_id).first()
            if exists is not None and exists.account_id == account.id and month and not exists.month_by_user:
                exists.statement_month = month
            if exists is None:
                db.add(
                    FinancialAccountDocument(
                        account_id=account.id, file_id=file_id, owner_id=owner_id, statement_month=month
                    )
                )
                linked += 1
    db.commit()
    return {"accounts_created": created, "documents_linked": linked}


def _known_account(db: Session, owner_id: str, proposal: Proposal) -> Any:
    """Return the owner's account a statement belongs to, or None. A card is also found by its last four digits."""
    from app.models import FinancialAccount

    own = db.query(FinancialAccount).filter(FinancialAccount.owner_id == owner_id, FinancialAccount.status != "ignored")
    account = own.filter(FinancialAccount.number_hash == proposal.key).first()
    if account is None and proposal.number is None and proposal.last4:
        # The issuer is written differently from letter to letter ("DKB", "Deutsche Kreditbank").
        cards = own.filter(
            FinancialAccount.kind == "credit_card", FinancialAccount.number_last4 == proposal.last4
        ).all()
        account = cards[0] if len(cards) == 1 else None
    return account


def link_statement(db: Session, record: Any) -> Any:
    """Link a processed document to the account and month it is the statement of; the caller commits.

    A file the person chose in the monthly checklist goes to the account and month they chose it for, one that was
    fetched from the bank (#1781) to the account it was fetched for.  Otherwise the
    document has to be a statement whose number belongs to an account that is already known: this never adds one.

    Returns:
        The ``FinancialAccountDocument``, or None when the document is no statement of a known account.
    """
    from app.models import FetchedStatement, FinancialAccount, FinancialAccountDocument, FinancialAccountMonth

    if not record.owner_id:
        return None
    link = db.query(FinancialAccountDocument).filter(FinancialAccountDocument.file_id == record.id).first()
    chosen = (
        db.query(FinancialAccountMonth)
        .join(FinancialAccount, FinancialAccount.id == FinancialAccountMonth.account_id)
        .filter(
            FinancialAccountMonth.owner_id == record.owner_id,
            FinancialAccount.owner_id == record.owner_id,
            FinancialAccountMonth.upload_hash == record.filehash,
        )
        .first()
    )
    if chosen is not None:
        account_id, month = chosen.account_id, chosen.month
        chosen.upload_hash = None
    elif link is not None:
        return link
    else:
        found = detect([record])
        fetched = (
            db.query(FetchedStatement)
            .filter(FetchedStatement.owner_id == record.owner_id, FetchedStatement.sha256 == record.filehash)
            .first()
        )
        account = _known_account(db, record.owner_id, found[0]) if found else None
        if fetched is not None:  # the bank said which account it belongs to
            account_id, month = fetched.account_id, (found[0].files[0][1] if found else None) or fetched.month
        elif account is not None:
            account_id, month = account.id, found[0].files[0][1]
        else:
            return None
    if link is None:
        link = FinancialAccountDocument(file_id=record.id, owner_id=record.owner_id)
        db.add(link)
    link.account_id, link.statement_month, link.month_by_user = account_id, month, chosen is not None
    db.flush()
    return link


@lru_cache(maxsize=1)
def _sources() -> tuple[dict[str, Any], ...]:
    return tuple(json.loads(SOURCES_FILE.read_text(encoding="utf-8"))["sources"])


def statement_source(account: Any) -> dict[str, Any]:
    """Return where the person gets the statement: their own link and note, else the built-in ones.

    ``hint_key`` names a built-in text (``statement_hint.<key>``); it is None when the person wrote their own note.
    """
    name = " ".join(str(account.institution or "").lower().split())
    known = next((s for s in _sources() if name in s.get("names", ()) or any(word in name for word in s["match"])), {})
    return {
        "url": account.statement_url or known.get("url"),
        "hint": account.statement_hint,
        "hint_key": None if account.statement_hint else known.get("hint"),
        "checked": None if account.statement_url else known.get("checked"),
    }


def web_address(value: str | None) -> str | None:
    """Return a cleaned web address for a link.

    Raises:
        ValueError: When it is not a plain ``https://`` address.
    """
    text = (value or "").strip()
    if not text:
        return None
    parts = urlsplit(text)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or re.search(r"\s", text):
        raise ValueError("The address must start with https://")
    return text


def number_key(number: str) -> tuple[str, str, str]:
    """Return (hash, last four, normalised) for a number typed by hand; IBANs are checked."""
    value = re.sub(r"[^A-Z0-9]", "", str(number).upper())
    if len(value) < 4:
        raise ValueError("The account number is too short")
    if value[:2].isalpha() and value[2:4].isdigit() and len(value) >= 15:
        if not _iban_valid(value):
            raise ValueError("This IBAN is not valid")
        return digest("account", value), value[-4:], value
    return digest("number", value), value[-4:], value


def _month_range(first: str, last: str, step: int) -> list[str]:
    year, month = int(first[:4]), int(first[5:7])
    end = (int(last[:4]), int(last[5:7]))
    months = []
    while (year, month) <= end and len(months) < 240:
        months.append(f"{year:04d}-{month:02d}")
        month += step
        while month > 12:
            month -= 12
            year += 1
    return months


def missing_months(months: list[str], rhythm: str, today: date | None = None) -> list[str]:
    """Return the months between the first filed statement and the last due one that have no statement."""
    step = {"monthly": 1, "quarterly": 3}.get(rhythm)
    filed = sorted(set(m for m in months if m))
    if not step or not filed:
        return []
    today = today or date.today()
    last_due = today.replace(day=1) - timedelta(days=1)
    last = max(filed[-1], last_due.strftime("%Y-%m"))
    expected = _month_range(filed[0], last, step)
    return [m for m in expected if m not in filed][-24:]
