"""Self-learning routing of the Tribe inbox by identifiers (#1487).

When a document of a Tribe's shared intake goes to exactly one person, the
customer, contract, insurance and tax numbers and IBANs in its text are
learned for that person. A later document that waits in the inbox and carries
only numbers learned for one and the same person is given to that person, if at
least one of them is not an IBAN: an account only says who pays (a parent may pay
for a child), so an IBAN alone yields a suggestion in the inbox, never a routing.

Deterministic, no AI. Only an HMAC of each normalised number (keyed from
``SESSION_SECRET``) and its last four characters are stored. A number learned
for two members is ambiguous and never routes.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentRecipient, FileRecord, LearnedIdentifier

logger = logging.getLogger(__name__)

REASON_LEARNED = "learned_identifier"
# Kinds that only suggest a person in the inbox and never route a document on their own.
WEAK_KINDS = frozenset({"iban"})
MAX_TEXT = 200_000
MAX_IDENTIFIERS = 30

_LABELS: dict[str, tuple[str, ...]] = {
    "insurance": (
        r"versicherungs(?:schein)?[- ]?(?:nummer|nr\.?)",
        r"vers\.?[- ]?(?:schein[- ]?)?nr\.?",
        r"police(?:n)?[- ]?(?:nummer|nr\.?)",
        r"versicherten[- ]?(?:nummer|nr\.?)",
        r"krankenversicherten[- ]?(?:nummer|nr\.?)",
        r"renten[- ]?versicherungs[- ]?(?:nummer|nr\.?)",
        r"policy (?:number|no\.?)",
    ),
    "customer": (
        r"kunden[- ]?(?:nummer|nr\.?)",
        r"kd\.?[- ]?nr\.?",
        r"mitglieds[- ]?(?:nummer|nr\.?)",
        r"customer (?:number|no\.?|id)",
        r"member(?:ship)? (?:number|no\.?)",
    ),
    "contract": (
        r"vertrags(?:konto)?[- ]?(?:nummer|nr\.?)",
        r"vertragskonto",
        r"contract (?:number|no\.?)",
    ),
    "tax": (
        r"steuer[- ]?(?:nummer|nr\.?)",
        r"steuer[- ]?id(?:entifikationsnummer)?",
        r"steuerliche identifikationsnummer",
        r"tax (?:id|number)",
    ),
}
# Labels match in any case; the number itself in upper case only, so a following word ("vom", "Datum")
# never sticks to it. Further groups after a space are short, carry a digit or are one letter, and
# never start a date.
_VALUE = (
    r"[:#.]?[ \t]*(?:lautet[ \t]*)?"
    r"([A-Z0-9][A-Z0-9./-]*(?<![./-])\b(?: (?:\d[A-Z0-9]{0,7}|[A-Z])\b(?![.,:/]\d)){0,4})"
)
_LABELLED = [(kind, re.compile(r"\b(?i:" + "|".join(labels) + r")[ \t]*" + _VALUE)) for kind, labels in _LABELS.items()]
_IBAN = re.compile(r"\b([A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?)\b")


@dataclass(frozen=True)
class Identifier:
    """One number found in a text: its kind, normalised value and display hint."""

    kind: str
    value: str

    @property
    def hint(self) -> str:
        return "…" + self.value[-4:]

    @property
    def digest(self) -> str:
        return digest(self.kind, self.value)


def _key() -> bytes:
    secret = (getattr(settings, "session_secret", "") or "").encode("utf-8")
    return hashlib.sha256(b"docuelevate-learned-identifiers:" + secret).digest()


def digest(kind: str, value: str) -> str:
    """Keyed hash of a normalised number; the number itself is never stored."""
    return hmac.new(_key(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()


def _normalise(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", raw.upper())


def _iban_valid(value: str) -> bool:
    if not 15 <= len(value) <= 34:
        return False
    moved = value[4:] + value[:4]
    digits = "".join(str(int(ch, 36)) for ch in moved)
    return int(digits) % 97 == 1


def extract(text: str | None) -> list[Identifier]:
    """Return the identifiers in *text*: labelled numbers and valid IBANs, at most 30."""
    if not text:
        return []
    text = text[:MAX_TEXT]
    found: dict[tuple[str, str], Identifier] = {}
    for kind, pattern in _LABELLED:
        for match in pattern.finditer(text):
            value = _normalise(match.group(1))
            if 4 <= len(value) <= 30 and sum(ch.isdigit() for ch in value) >= 4:
                found.setdefault((kind, value), Identifier(kind, value))
    for match in _IBAN.finditer(text.upper()):
        value = _normalise(match.group(1))
        if _iban_valid(value):
            found.setdefault(("iban", value), Identifier("iban", value))
    return list(found.values())[:MAX_IDENTIFIERS]


def _single_person(db: Session, record: FileRecord, assigned: bool = False) -> str | None:
    """The one person a Tribe intake document belongs to, else ``None`` (shared, Tribe-wide, waiting).

    ``assigned`` also accepts a document that someone handed to a member by hand
    (owner transfer), even if it did not come in through the Tribe intake.
    """
    if not (record.tribe_intake or assigned):
        return None
    if record.assignment_pending or not record.is_private or not record.owner_id:
        return None
    others = db.query(DocumentRecipient.id).filter(DocumentRecipient.file_id == record.id).first()
    return None if others is not None else str(record.owner_id)


def learn(db: Session, record: FileRecord, assigned: bool = False) -> int:
    """Learn the numbers of a Tribe intake document that belongs to exactly one person.

    ``assigned`` also learns from a document a person handed to a member by hand.
    Returns how many identifiers were recorded or refreshed. The caller commits.
    """
    person = _single_person(db, record, assigned)
    if person is None:
        return 0
    now = datetime.now(timezone.utc)
    count = 0
    for ident in extract(record.ocr_text):
        row = (
            db.query(LearnedIdentifier)
            .filter(
                LearnedIdentifier.tribe_id == record.tribe_id,
                LearnedIdentifier.kind == ident.kind,
                LearnedIdentifier.digest == ident.digest,
                LearnedIdentifier.user_id == person,
            )
            .first()
        )
        if row is not None:
            if row.source_file_id != record.id:
                row.hits = (row.hits or 0) + 1
                row.last_seen_at = now
            count += 1
            continue
        try:
            with db.begin_nested():
                db.add(
                    LearnedIdentifier(
                        tribe_id=record.tribe_id,
                        user_id=person,
                        kind=ident.kind,
                        digest=ident.digest,
                        hint=ident.hint,
                        source_file_id=record.id,
                    )
                )
            count += 1
        except IntegrityError:
            pass  # learned by a parallel run
    return count


def match(db: Session, tribe_id: str, text: str | None) -> dict[str, list[Identifier]]:
    """Map each member to the unambiguous learned numbers of theirs found in *text*."""
    idents = extract(text)
    if not idents:
        return {}
    rows = (
        db.query(LearnedIdentifier.digest, LearnedIdentifier.user_id)
        .filter(LearnedIdentifier.tribe_id == tribe_id, LearnedIdentifier.digest.in_([i.digest for i in idents]))
        .all()
    )
    owners: dict[str, set[str]] = {}
    for row in rows:
        owners.setdefault(row.digest, set()).add(str(row.user_id))
    result: dict[str, list[Identifier]] = {}
    for ident in idents:
        people = owners.get(ident.digest, set())
        if len(people) == 1:
            result.setdefault(next(iter(people)), []).append(ident)
    return result


def suggest(db: Session, record: FileRecord) -> str | None:
    """The one member all recognised numbers of *record* point to, else ``None``."""
    matches = match(db, record.tribe_id, record.ocr_text)
    return next(iter(matches)) if len(matches) == 1 else None


def route_waiting(db: Session, record: FileRecord) -> str | None:
    """Give a waiting Tribe intake document to the person its numbers point to; return them.

    Only members of the Tribe qualify (checked by :func:`assign`). The caller commits.
    """
    from app.utils.tribe_inbox import assign

    if not record.tribe_intake or not record.assignment_pending:
        return None
    matches = match(db, record.tribe_id, record.ocr_text)
    if len(matches) != 1:
        return None
    person, idents = next(iter(matches.items()))
    if not any(i.kind not in WEAK_KINDS for i in idents):
        # An IBAN only says who pays, not whom the letter is about: suggest, never route on it alone.
        return None
    evidence = [f"{ident.kind} {ident.hint}" for ident in idents]
    if not assign(db, record, audience="person", people=[person], reason=REASON_LEARNED, evidence=evidence):
        return None
    logger.info("Tribe inbox document %s routed by a learned identifier", record.id)
    return person


def route_or_learn(db: Session, file_id: int | None) -> str | None:
    """Before delivery: route a waiting Tribe intake document, or learn from an assigned one.

    Never raises; returns the person a waiting document was given to.
    """
    if not file_id:
        return None
    try:
        record = db.get(FileRecord, file_id)
        if record is None or not record.tribe_intake:
            return None
        person = route_waiting(db, record)
        if person is None:
            learn(db, record)
        from app.utils.attention_items import KIND_ASSIGN, STATE_OBSOLETE, close_for_file, produce_assign, safe_produce

        if record.assignment_pending:
            safe_produce("assign_person", produce_assign, db, record)  # ask the Tribe admins (#1585)
        else:
            close_for_file(db, KIND_ASSIGN, int(record.id), state=STATE_OBSOLETE)
        db.commit()
        return person
    except Exception as exc:  # noqa: BLE001 - routing help must never block delivery
        db.rollback()
        logger.warning("Learned identifier routing failed for file_id=%s: %s", file_id, type(exc).__name__)
        return None
