"""Whether the paper of a letter has to be kept (#1950). Rules with a source, no AI.

The hint names only what must be kept. It never says that paper may go: for everything without a rule, and once the
last day of a rule is over, the answer is "not known". It reads what was recognised and changes nothing.

The rules are those of Germany. ``docs/howto/PaperOriginals.md`` shows the same table for people to check; a test
compares both. The laws and the page of the consumer advice centre were read on 2027-01-01.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, TaxItem
from app.utils.protection import document_date, metadata_of

KEEP = "keep"
UNTIL = "until"
NOT_KNOWN = "not_known"

_LAW = "https://www.gesetze-im-internet.de"
_ADVICE = (
    "Verbraucherzentrale, Aufbewahrungspflichten (23.10.2025)",
    "https://www.verbraucherzentrale.de/wissen/digitale-welt/datenschutz/"
    "aufbewahrungspflichten-welche-unterlagen-muss-ich-wie-lange-behalten-84296",
)


@dataclass(frozen=True)
class Rule:
    """One kind of paper.

    ``years`` counts from the end of the year on the letter; ``None`` means for good. ``words`` is searched in the kind
    of document, with ``in_title`` in its title too. ``purposes`` are those of a tax entry (see tax_categories).
    """

    key: str
    words: str
    source: str
    url: str
    years: int | None = None
    in_title: bool = True
    purposes: frozenset[str] = frozenset()
    categories: frozenset[str] = frozenset()


RULES: tuple[Rule, ...] = (
    Rule(
        "civil_status",
        r"(geburts|heirats|ehe|sterbe|adoptions|namens\w*)urkunde|stammbuch|scheidungsurteil|"
        r"(birth|marriage|death|adoption) certificate",
        "§ 54 PStG",
        f"{_LAW}/pstg/__54.html",
    ),
    Rule(
        "will",
        r"testament\b|erbvertrag|\blast will\b",
        "§ 2247 BGB",
        f"{_LAW}/bgb/__2247.html",
    ),
    Rule("directive", r"patientenverfügung|living will|advance directive", *_ADVICE),
    Rule("inheritance", r"erbschein|certificate of inheritance", *_ADVICE),
    Rule(
        "deed",
        r"notar(iell|vertrag|urkunde)|grundbuch|grundschuld|\bnotarial\b|\bdeed\b|land register",
        "§ 47 BeurkG",
        f"{_LAW}/beurkg/__47.html",
    ),
    Rule(
        "court",
        r"\w*urteil\b|vollstreckungs(bescheid|titel)|vollstreckbar|gerichtlicher vergleich|\bcourt (order|ruling)\b|"
        r"\bjudge?ment\b",
        "§ 197 BGB",
        f"{_LAW}/bgb/__197.html",
    ),
    Rule(
        "vehicle",
        r"zulassungsbescheinigung|fahrzeugbrief|vehicle registration|vehicle title",
        "§ 15 FZV",
        f"{_LAW}/fzv_2023/BJNR0C70B0023.html",
    ),
    Rule(
        "identity",
        r"reisepass|personalausweis|aufenthaltstitel|sozialversicherungsausweis|\bpassport\b|\bidentity card\b",
        *_ADVICE,
    ),
    Rule(
        "security",
        r"sparbuch|wertpapierurkunde|aktienurkunde|schuldschein|lebensversicherung(spolice|sschein)|"
        r"savings book|share certificate|promissory note",
        "§ 808 BGB",
        f"{_LAW}/bgb/__808.html",
    ),
    Rule(
        "certificate",
        r"(?<!er)zeugnis|\bdiplom(?![-.\w])|(gesellen|meister|facharbeiter)brief|approbation|"
        r"\w*urkunde\b|\bdiploma\b|(?<!tax )\bcertificate\b",
        *_ADVICE,
    ),
    Rule(
        "pension",
        r"meldung zur sozialversicherung|meldebescheinigung zur sozialversicherung|rentenbescheid|"
        r"versicherungsverlauf|lohnsteuerbescheinigung|pension (notice|statement)|wage tax (certificate|statement)",
        *_ADVICE,
    ),
    Rule("tax_assessment", r"steuerbescheid|tax assessment", *_ADVICE),
    Rule(
        "contract",
        r"vertrag|vereinbarung|bürgschaft|vollmacht|\bcontract\b|\bagreement\b|\bguarantee agreement\b",
        "§ 416 ZPO",
        f"{_LAW}/zpo/__416.html",
        in_title=False,
    ),
    Rule(
        "accounts",
        r"jahresabschluss|bilanz\b|lagebericht|\binventar\b|kassenbuch|hauptbuch|anlage(n)?verzeichnis|"
        r"einnahmen-?\s?(überschuss|überschuß)|gewinnermittlung|annual accounts|balance sheet|general ledger|cash book",
        "§ 147 AO",
        f"{_LAW}/ao_1977/__147.html",
        years=10,
    ),
    Rule(
        "business",
        r"(?!)",  # only by the tax entry
        "§ 147 AO",
        f"{_LAW}/ao_1977/__147.html",
        years=8,
        purposes=frozenset({"business"}),
    ),
    Rule("tax", r"(?!)", *_ADVICE, years=4, purposes=frozenset({"private", "employee", "rental"})),
    Rule("bank", r"kontoauszug|bank statement|account statement", *_ADVICE, years=3),
    Rule(
        "craftsman",
        r"handwerkerrechnung|craftsman",
        "§ 14b UStG",
        f"{_LAW}/ustg_1980/__14b.html",
        years=2,
        categories=frozenset({"household_services"}),
    ),
    Rule("purchase", r"quittung|kassenbon|kassenbeleg|kaufbeleg|garantie(karte|schein)|\breceipt\b", *_ADVICE, years=2),
)

_PATTERNS = {rule.key: re.compile(rule.words, re.IGNORECASE) for rule in RULES}


@dataclass(frozen=True)
class KeepHint:
    """What is known about keeping the paper: ``keep``, ``until`` a day, or ``not_known``."""

    answer: str
    rule: Rule | None = None
    until: date | None = None

    @property
    def reason_key(self) -> str | None:
        """Translation key of the reason."""
        return f"paper.rule_{self.rule.key}" if self.rule else None


def advise(
    kinds: str,
    title: str = "",
    written: date | None = None,
    tax: list[tuple[str | None, str | None]] | None = None,
    today: date | None = None,
) -> KeepHint:
    """Return the strictest rule that fits.

    Args:
        kinds: The recognised kinds of the document.
        title: Its title.
        written: The date on it. Without one, no last day can be worked out.
        tax: Category and purpose of its tax entries.
        today: For tests.
    """
    entries = tax or []
    found = [
        rule
        for rule in RULES
        if _PATTERNS[rule.key].search(f"{kinds} | {title}" if rule.in_title else kinds)
        or any(category in rule.categories or purpose in rule.purposes for category, purpose in entries)
    ]
    for rule in found:
        if rule.years is None:
            return KeepHint(KEEP, rule)
    if written is None or not found:
        return KeepHint(NOT_KNOWN)
    longest = max(found, key=lambda rule: rule.years or 0)
    until = date(written.year + (longest.years or 0), 12, 31)
    # A day that is over would read like a permission, so nothing is said then.
    return KeepHint(UNTIL, longest, until) if until >= (today or date.today()) else KeepHint(NOT_KNOWN)


def hint_for(db: Session, record: FileRecord) -> KeepHint | None:
    """Return the hint for a letter, or ``None`` while the operator has not switched it on. Only reads."""
    if not settings.paper_keep_hint_enabled:
        return None
    from app.utils.tax_categories import default_purpose

    metadata: dict[str, Any] = metadata_of(record)
    rows = db.query(TaxItem.category, TaxItem.purpose).filter(
        TaxItem.file_id == record.id, TaxItem.status != "rejected"
    )
    return advise(
        " | ".join(str(metadata.get(key) or "") for key in ("document_type", "kommunikationsart")).replace("_", " "),
        str(record.document_title or metadata.get("title") or ""),
        document_date(record),
        [(category, purpose or default_purpose(category)) for category, purpose in rows],
    )
