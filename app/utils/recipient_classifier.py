"""Deterministic recipient check for household documents (#1143).

Given a document's text and the identity profiles of a Tribe, decide whom the
document is for. Every signal is explainable and deterministic; no AI is used.

Signals:
- **strong**: a name, alias or household label in the address block (the top
  of the first page), an e-mail address, or a customer/contract/insurance
  identifier of at least ``MIN_STRONG_IDENTIFIER`` characters.
- **weak**: a name or alias elsewhere in the text, a shorter identifier, or a
  postal address line.

Rows of an exported table (call lists, transaction logs) say who somebody dealt
with, not whom the document is for, so names in them are no signal. Identifiers
must stand alone: digits inside a longer number are no match.

Decisions (Christian, 2026-11-30, recorded on #1142):
- ``auto``: exactly one person with a strong signal.
- ``shared``: several people with strong signals (e.g. a couple's tax return),
  or a household label. Health and financial documents that would be shared
  go to ``review`` instead.
- ``review``: only weak signals.
- ``unmatched``: no signal at all.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

CLASSIFIER_VERSION = 2
ADDRESS_ZONE_CHARS = 1200
MAX_TEXT_CHARS = 60000
# Shorter numbers turn up by chance in price lists, statistics and terms of use.
MIN_STRONG_IDENTIFIER = 8
TABLE_ROW_SEPARATORS = 3

SENSITIVE_HEALTH = re.compile(
    r"\b(arzt|ärzt|praxis|klinik|krankenhaus|befund|diagnose|rezept|krankenkasse|krankenversicherung|"
    r"heilbehandlung|therapie|labor|patient|arbeitsunfähig|zahnarzt)\w*",
    re.IGNORECASE,
)
SENSITIVE_FINANCE = re.compile(
    r"\b(kontoauszug|girokonto|depot|kredit|darlehen|steuerbescheid|einkommensteuer|lohnabrechnung|"
    r"gehaltsabrechnung|entgeltabrechnung|iban|schufa|bank)\w*",
    re.IGNORECASE,
)


@dataclass
class Profile:
    """Identity signals of one person or household (see ``RecipientProfile``)."""

    label: str
    kind: str = "person"
    user_id: str | None = None
    names: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    identifiers: list[str] = field(default_factory=list)
    addresses: list[str] = field(default_factory=list)
    member_ids: list[str] = field(default_factory=list)

    @property
    def people(self) -> list[str]:
        """Users this profile stands for."""
        if self.kind == "household":
            return list(self.member_ids)
        return [self.user_id] if self.user_id else []


@dataclass
class Result:
    """Outcome of the recipient check for one document."""

    decision: str
    category: str
    confidence: float
    recipients: list[str]
    evidence: list[dict[str, str]]
    #: Several people are named for certain and only the sharing needs a review (health, finance).
    several_certain: bool = False

    def to_values(self) -> dict[str, Any]:
        """Return the column values for ``RecipientClassification``."""
        return {
            "decision": self.decision,
            "category": self.category,
            "confidence": round(self.confidence, 3),
            "recipients": json.dumps(self.recipients),
            "evidence": json.dumps(self.evidence, ensure_ascii=False),
            "classifier_version": CLASSIFIER_VERSION,
        }


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").casefold()
    for src, dst in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(src, dst)
    return re.sub(r"\s+", " ", text)


def _compact(text: str) -> str:
    return re.sub(r"[^0-9a-z]", "", _fold(text))


def _without_table_rows(text: str) -> str:
    """Drop the rows of ``;`` separated exports."""
    return "\n".join(line for line in text.splitlines() if line.count(";") < TABLE_ROW_SEPARATORS)


def _identifier_pattern(identifier: str) -> re.Pattern[str] | None:
    """Match *identifier*, but not as part of a longer number or word.

    A long identifier may be printed with spaces or punctuation inside, a short one must appear in one piece.
    """
    chars = _compact(identifier)
    if len(chars) < 5:
        return None
    gap = r"[ ./-]{0,3}" if len(chars) >= MIN_STRONG_IDENTIFIER else ""
    return re.compile(r"(?<![0-9a-z])" + gap.join(map(re.escape, chars)) + r"(?![0-9a-z])")


def _name_pattern(name: str) -> re.Pattern[str] | None:
    words = [w for w in re.split(r"[\s,]+", _fold(name)) if w]
    if not words:
        return None
    if len(words) == 1:
        body = re.escape(words[0])
    else:
        # "Julia Krakau" also matches "Krakau, Julia" and "Krakau Julia".
        forward = r"\W+".join(re.escape(w) for w in words)
        backward = r"\W+".join(re.escape(w) for w in [words[-1], *words[:-1]])
        body = f"(?:{forward}|{backward})"
    return re.compile(rf"(?<![0-9a-z]){body}(?![0-9a-z])")


def category_of(text: str, document_type: str | None = None) -> str:
    """Return ``health``, ``finance`` or ``other`` for the document."""
    sample = f"{document_type or ''}\n{(text or '')[:MAX_TEXT_CHARS]}"
    if SENSITIVE_HEALTH.search(sample):
        return "health"
    if SENSITIVE_FINANCE.search(sample):
        return "finance"
    return "other"


def classify(text: str, profiles: list[Profile], document_type: str | None = None) -> Result:
    """Decide whom the document with *text* is for."""
    text = (text or "")[:MAX_TEXT_CHARS]
    folded = _fold(text)
    prose = _fold(_without_table_rows(text))
    zone = _fold(_without_table_rows(text[:ADDRESS_ZONE_CHARS]))
    category = category_of(text, document_type)

    strong: dict[str, list[dict[str, str]]] = {}
    weak: dict[str, list[dict[str, str]]] = {}
    household_hit = False

    def note(target: dict, profile: Profile, signal: str, value: str) -> None:
        for person in profile.people:
            target.setdefault(person, []).append({"profile": profile.label, "signal": signal, "value": value})

    for profile in profiles:
        for name in [*profile.names, *profile.aliases]:
            pattern = _name_pattern(name)
            if pattern is None:
                continue
            if pattern.search(zone):
                note(strong, profile, "name_in_address", name)
                household_hit = household_hit or profile.kind == "household"
            elif pattern.search(prose):
                note(weak, profile, "name_in_text", name)
        for email in profile.emails:
            if email and _fold(email) in folded:
                note(strong, profile, "email", email)
        for identifier in profile.identifiers:
            ident = _identifier_pattern(identifier)
            if ident is not None and ident.search(folded):
                certain = len(_compact(identifier)) >= MIN_STRONG_IDENTIFIER
                note(strong if certain else weak, profile, "identifier", identifier)
        for address in profile.addresses:
            line = _fold(address).strip()
            if len(line) >= 6 and line in folded:
                note(weak, profile, "address", address)

    if strong:
        recipients = sorted(strong)
        evidence = [item for person in recipients for item in strong[person]]
        if len(recipients) == 1:
            exact = any(item["signal"] in ("email", "identifier") for item in evidence)
            return Result("auto", category, 0.95 if exact else 0.9, recipients, evidence)
        if category in ("health", "finance") and not household_hit:
            return Result("review", category, 0.6, recipients, evidence, several_certain=True)
        return Result("shared", category, 0.85, recipients, evidence)
    if weak:
        recipients = sorted(weak)
        return Result("review", category, 0.5, recipients, [i for p in recipients for i in weak[p]])
    return Result("unmatched", category, 0.0, [], [])


def profile_from_row(row: Any) -> Profile:
    """Build a :class:`Profile` from a ``RecipientProfile`` row."""

    def items(value: str | None) -> list[str]:
        try:
            data = json.loads(value) if value else []
        except ValueError:
            return []
        return [str(v).strip() for v in data if str(v).strip()] if isinstance(data, list) else []

    return Profile(
        label=row.label,
        kind=row.kind or "person",
        user_id=row.user_id,
        names=items(row.names),
        aliases=items(row.aliases),
        emails=items(row.emails),
        identifiers=items(row.identifiers),
        addresses=items(row.addresses),
        member_ids=items(row.member_ids),
    )
