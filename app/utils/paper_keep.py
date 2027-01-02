"""Whether the paper of a letter has to be kept (#1950). Rules with a source, no AI.

The hint names what must be kept, and for a short list of everyday papers it says that the file is enough (the
maintainer decided this on 2027-01-02). That needs a qualified time stamp on a readable, complete original; without one
the paper has its usual last day. For everything without a rule the answer is "not known". A time stamp proves that the
file was not changed since, not that it is a true copy of the paper, so it never replaces a deed or a signed contract.
Only a file with a qualified signature is itself the original. The hint reads what was recognised and changes nothing.

The rules are those of Germany. ``docs/howto/PaperOriginals.md`` shows the same table for people to check; a test
compares both. The laws and the page of the consumer advice centre were read on 2027-01-01, those about scans a day later.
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
FILE_ENOUGH = "file_enough"
FILE_ORIGINAL = "file_original"
NOT_KNOWN = "not_known"

_LAW = "https://www.gesetze-im-internet.de"
#: A court weighs every kind of proof freely, so a payment can be shown with a scan.
_FREE_PROOF = ("§ 286 ZPO", f"{_LAW}/zpo/__286.html")
SIGNED_SOURCE = ("§ 371a ZPO", f"{_LAW}/zpo/__371a.html")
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
    ``scan`` says what a stamped file is worth: a law or an authority that accepts it, or ``None`` for the paper only.
    """

    key: str
    words: str
    source: str
    url: str
    years: int | None = None
    in_title: bool = True
    purposes: frozenset[str] = frozenset()
    categories: frozenset[str] = frozenset()
    scan: tuple[str, str] | None = None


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
    Rule(
        "tax_proof",
        r"(zuwendungs|spenden)(bestätigung|bescheinigung|quittung|nachweis)|(?<!lohn)steuerbescheinigung|"
        r"donation receipt|tax certificate",
        "§ 50 EStDV",
        f"{_LAW}/estdv_1955/__50.html",
        years=4,
        categories=frozenset({"donations", "capital_income"}),
    ),
    Rule("rental", r"(?!)", *_ADVICE, years=4, purposes=frozenset({"rental"})),
    Rule(
        "tax",
        r"(?!)",
        *_ADVICE,
        years=4,
        purposes=frozenset({"private", "employee"}),
        scan=("Landesamt für Steuern Niedersachsen, Belege", "https://lstn.niedersachsen.de/download/230950"),
    ),
    Rule("bank", r"kontoauszug|bank statement|account statement", *_ADVICE, years=3, scan=_FREE_PROOF),
    Rule(
        "craftsman",
        r"handwerkerrechnung|craftsman",
        "§ 14b UStG",
        f"{_LAW}/ustg_1980/__14b.html",
        years=2,
        categories=frozenset({"household_services"}),
        scan=("§ 14b UStG", f"{_LAW}/ustg_1980/__14b.html"),
    ),
    Rule("warranty", r"garantie(karte|schein)|\bwarranty\b|guarantee card", *_ADVICE, years=2),
    Rule(
        "purchase",
        r"quittung|kassenbon|kassenbeleg|kaufbeleg|\breceipt\b",
        *_ADVICE,
        years=2,
        scan=_FREE_PROOF,
    ),
)

_PATTERNS = {rule.key: re.compile(rule.words, re.IGNORECASE) for rule in RULES}


@dataclass(frozen=True)
class KeepHint:
    """What is known about the paper: ``keep``, ``until`` a day, ``file_enough``, ``file_original`` or ``not_known``."""

    answer: str
    rule: Rule | None = None
    until: date | None = None

    @property
    def reason_key(self) -> str | None:
        """Translation key of the reason."""
        if self.answer == FILE_ORIGINAL:
            return "paper.signed"
        if self.rule is None:
            return None
        return f"paper.{'scan' if self.answer == FILE_ENOUGH else 'rule'}_{self.rule.key}"

    @property
    def note_key(self) -> str | None:
        """Translation key of a second sentence: a business may replace paper by scans, but not without its own rules."""
        return "paper.scan_business" if self.answer == UNTIL and self.rule and self.rule.key == "business" else None

    @property
    def source(self) -> tuple[str, str] | None:
        """Name and address of the source."""
        if self.answer == FILE_ORIGINAL:
            return SIGNED_SOURCE
        if self.rule is None:
            return None
        return self.rule.scan if self.answer == FILE_ENOUGH else (self.rule.source, self.rule.url)


def advise(
    kinds: str,
    title: str = "",
    written: date | None = None,
    tax: list[tuple[str | None, str | None]] | None = None,
    today: date | None = None,
    *,
    stamped: bool = False,
    signed: bool = False,
) -> KeepHint:
    """Return the strictest rule that fits.

    Args:
        kinds: The recognised kinds of the document.
        title: Its title.
        written: The date on it. Without one, no last day can be worked out.
        tax: Category and purpose of its tax entries.
        today: For tests.
        stamped: The original is readable, complete and has a qualified time stamp.
        signed: Every signature in the file is a qualified one.
    """
    entries = tax or []
    found = [
        rule
        for rule in RULES
        if _PATTERNS[rule.key].search(f"{kinds} | {title}" if rule.in_title else kinds)
        or any(category in rule.categories or purpose in rule.purposes for category, purpose in entries)
    ]
    for_good = [rule for rule in found if rule.years is None]
    # An official electronic copy of a deed or a certificate is signed too, and its paper still counts.
    if signed and all(rule.key == "contract" for rule in for_good):
        return KeepHint(FILE_ORIGINAL)
    if for_good:
        return KeepHint(KEEP, for_good[0])
    if not found:
        return KeepHint(NOT_KNOWN)
    longest = max(found, key=lambda rule: rule.years or 0)
    if stamped and all(rule.scan for rule in found):
        return KeepHint(FILE_ENOUGH, longest)
    if written is None:
        return KeepHint(NOT_KNOWN)
    until = date(written.year + (longest.years or 0), 12, 31)
    # A day that is over would read like a permission, so nothing is said then.
    return KeepHint(UNTIL, longest, until) if until >= (today or date.today()) else KeepHint(NOT_KNOWN)


def _file_counts(db: Session, record: FileRecord) -> bool:
    """Whether the original has a qualified time stamp, can be read well and misses no page."""
    from app.utils.arrival_stamp import QUALIFIED, stamp_of

    if record.page_completeness == "incomplete":
        return False
    if record.ocr_quality_score is not None and record.ocr_quality_score < settings.text_quality_threshold:
        return False
    stamp = stamp_of(db, record)
    return stamp is not None and stamp.issuer_state == QUALIFIED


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
        stamped=_file_counts(db, record),
        signed=record.signature_level == "qualified",
    )
