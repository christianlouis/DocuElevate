"""Read the lines of a statement PDF by rule, from its text layer (#1632).  No AI.

Banks print statements differently, so the rules only look for what all of them have: a line that starts with a date
and ends with an amount, and a balance before and after.  The proof is arithmetic: lines are returned only when the
opening balance plus all lines gives exactly the closing balance.  A layout the rules misread therefore yields
nothing instead of wrong lines.

One PDF can hold several accounts (current account, savings and card in one report); each block between an opening
and a closing balance is checked on its own.
"""

from __future__ import annotations

import logging
import re
import subprocess  # nosec B404 - fixed command, no shell
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from app.services.fints_client import Line
from app.utils.payment_kind import read_kind

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 60
MAX_TEXT = 3_000_000
MAX_TEXT_ROWS = 12

_AMOUNT = re.compile(
    r"(?<![\d.,/:])(?P<pre>[+\-−]\s?)?(?P<int>\d{1,3}(?:\.\d{3})+|\d+),(?P<dec>\d{2})(?![\d,.%])"
    r"(?P<post>\s?[+\-−](?!\S)|\s(?:EUR\s)?[SH](?![\w.]))?"
)
#: Text recognition often puts a space into an amount at the end of a row: "-450, 00".
_SCANNED_AMOUNT = re.compile(r"(\d) ?, ?(\d{2})(?=(?: ?[+\-−SH])?[ \t]*$)", re.MULTILINE)
_DAY = r"\d{2}\.\d{2}\.(?:\d{4}|\d{2}(?!\d))?|\d{2}\.\d{2}(?![\d.,])"
_BOOKED = re.compile(rf"^\s{{0,60}}(?P<first>{_DAY})(?:\s+(?P<second>{_DAY}))?\s+(?=\S)")
_FULL_DATE = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4}|\d{2})\b")
_PERIOD = re.compile(r"\b(?:vom|von)\s*(\d{2}\.\d{2}\.\d{2,4})\s*(?:bis|-)\s*(\d{2}\.\d{2}\.\d{2,4})", re.IGNORECASE)
_OPENING = re.compile(
    r"alter\s+(?:konto)?(?:saldo|stand)|anfangs(?:saldo|bestand)|saldovortrag|saldo\s+letzte\s+abrechnung"
    r"|saldo\s+der\s+letzten\s+abrechnung",
    re.IGNORECASE,
)
_CLOSING = re.compile(r"neuer\s+(?:konto)?(?:saldo|stand)|end(?:saldo|bestand)", re.IGNORECASE)
_EITHER = re.compile(r"kontostand\s+(?:am|vom|per)\b", re.IGNORECASE)
_NOT_A_LINE = re.compile(r"zwischensumme|übertrag\s+(?:von|auf)\s+(?:seite|blatt)|^\s*summe\b", re.IGNORECASE)
_DEBIT_HEAD = re.compile(
    r"(?:betrag\s+)?soll(?:\s+(?:in\s+)?EUR)?|belastung(?:en)?(?:\s+in\s+EUR)?|lastschrift\b", re.I
)
_CREDIT_HEAD = re.compile(r"(?:betrag\s+)?haben(?:\s+(?:in\s+)?EUR)?|gutschrift(?:en)?(?:\s+in\s+EUR)?", re.I)
_CREDIT_WORD = re.compile(
    r"gutschrift|zahlung\s+erhalten|zahlung/überweisung|\bCR\b|gehalt|zahlungseingang", re.IGNORECASE
)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Za-z0-9])")
_ACCOUNT_NAME = re.compile(r"konto|geld|giro|spar|depot|karte|visa|master", re.IGNORECASE)
_FOOTER = re.compile(r"\b(?:seite|blatt)\s+\d+\s+von\s+\d+|\bBIC:|ust-?id", re.IGNORECASE)


@dataclass
class _Amount:
    cents: int
    signed: bool
    end: int


@dataclass
class _Row:
    """A dated row with its amount and the text rows below it."""

    booked: str
    valued: str | None
    amounts: list[_Amount]
    title: str
    below: list[str] = field(default_factory=list)
    heads: tuple[int, int] | None = None

    def text(self) -> str:
        return " ".join([self.title, *self.below])


@dataclass
class _Balance:
    kind: str  # opening, closing or either
    cents: int
    row: int


@dataclass
class Block:
    """The verified lines of one account in the PDF.

    ``iban`` is None when the PDF does not name it nearby; ``ambiguous`` then says that the PDF covers several accounts.
    """

    iban: str | None
    lines: list[Line]
    ambiguous: bool = False


@dataclass
class Statement:
    """Everything read from one PDF. ``unproven`` says that there were dated amounts but the balances do not fit."""

    blocks: list[Block] = field(default_factory=list)
    unproven: bool = False


def _amounts(text: str) -> list[_Amount]:
    found = []
    for match in _AMOUNT.finditer(text):
        value = int(match["int"].replace(".", "")) * 100 + int(match["dec"])
        mark = ((match["pre"] or "") + (match["post"] or "")).replace("−", "-")
        negative = "-" in mark or mark.rstrip().endswith("S")
        found.append(_Amount(-value if negative else value, bool(mark.strip()), match.end("dec")))
    return found


def _heads(text: str) -> tuple[int, int] | None:
    """Return where the debit and credit columns end, when this row is a table header with both."""
    if _AMOUNT.search(text):
        return None
    debit, credit = _DEBIT_HEAD.search(text), _CREDIT_HEAD.search(text)
    if not debit or not credit or credit.start() - debit.end() < 2:
        return None
    return debit.end(), credit.end()


def _full(day: str) -> date | None:
    match = _FULL_DATE.search(day)
    if not match:
        return None
    year = int(match[3]) + (2000 if len(match[3]) == 2 else 0)
    try:
        return date(year, int(match[2]), int(match[1]))
    except ValueError:
        return None


def statement_end(text: str) -> date | None:
    """Return the end of the statement period: "vom … bis …", else the latest date printed anywhere up to today."""
    periods = [end for _, end in _PERIOD.findall(text)]
    if periods:
        return _full(periods[0])
    today = date.today()
    days = [d for d in (_full(m.group()) for m in _FULL_DATE.finditer(text)) if d and d <= today]
    return max(days, default=None)


def _day(value: str, last: date | None) -> date | None:
    """Return a printed day as date; a day without a year is the latest one that is not after the statement."""
    full = _full(value)
    if full or last is None:
        return full
    numbers = [int(part) for part in value.strip(".").split(".")[:2]]
    for year in (last.year, last.year - 1):
        try:
            found = date(year, numbers[1], numbers[0])
        except ValueError:
            continue
        if found <= last:
            return found
    return None


def _scan(rows: list[str]) -> tuple[list[tuple[int, _Row]], list[_Balance]]:
    booked: list[tuple[int, _Row]] = []
    balances: list[_Balance] = []
    heads: tuple[int, int] | None = None
    current: _Row | None = None
    for number, raw in enumerate(rows):
        text = raw.rstrip()
        if not text.strip():
            continue
        found_heads = _heads(text)
        if found_heads:
            heads, current = found_heads, None
            continue
        kind = next(
            (k for k, p in (("opening", _OPENING), ("closing", _CLOSING), ("either", _EITHER)) if p.search(text)), None
        )
        amounts = _amounts(text)
        if kind:
            current = None
            if amounts:
                balances.append(_Balance(kind, amounts[-1].cents, number))
            continue
        if _NOT_A_LINE.search(text) or _FOOTER.search(text):
            current = None
            continue
        start = _BOOKED.match(text)
        if start and amounts and text[amounts[-1].end :].strip(" +-−SH€EUR") == "":
            first = _AMOUNT.search(text, start.end())
            title = text[start.end() : first.start()] if first else ""
            current = _Row(start["first"], start["second"], amounts, " ".join(title.split()), heads=heads)
            booked.append((number, current))
        elif current and len(current.below) < MAX_TEXT_ROWS:
            # Some banks print the value date below the booking date.
            second = re.match(rf"^\s{{0,60}}({_DAY})(?:\s+|$)", text)
            if second and current.valued is None and not amounts:
                current.valued = second[1]
                text = text[second.end() :]
            if text.strip():
                current.below.append(" ".join(text.split()))
    return booked, balances


_Sign = Callable[[_Row, _Amount], int]


def _by_mark(row: _Row, amount: _Amount) -> int:
    """Use the printed sign, else the column, else the plain number."""
    if amount.signed or row.heads is None:
        return amount.cents
    debit, credit = row.heads
    return -abs(amount.cents) if abs(amount.end - debit) < abs(amount.end - credit) else abs(amount.cents)


def _by_word(row: _Row, amount: _Amount) -> int:
    """Without any sign, everything is a charge except rows that say they are a credit."""
    if amount.signed:
        return amount.cents
    return abs(amount.cents) if _CREDIT_WORD.search(row.text()) else -abs(amount.cents)


def _prove(rows: list[_Row], opening: int, closing: int) -> list[int] | None:
    """Return the amounts of *rows* if one way to read them leads from the opening to the closing balance."""
    if not rows:
        return None
    signs: tuple[_Sign, ...] = (_by_mark, _by_word)
    # A running balance can be printed behind the amount, so the second amount from the right is tried too.
    for place in (-1, -2):
        for sign in signs:
            values = [sign(r, r.amounts[place] if len(r.amounts) >= -place else r.amounts[-1]) for r in rows]
            for start, end in ((opening, closing), (-opening, -closing)):  # cards print a debt without a sign
                if start + sum(values) == end:
                    return values
    return None


def _to_lines(rows: list[_Row], values: list[int], last: date | None) -> list[Line] | None:
    lines = []
    for row, value in zip(rows, values, strict=True):
        booked = _day(row.booked, last)
        if booked is None:
            return None
        # Giro statements name the kind of booking first and the person below; card statements only have the title.
        kind_first = bool(row.below) and not row.title.count(",") and len(row.title.split()) <= 3
        counterparty = row.below[0] if kind_first else row.title
        lines.append(
            Line(
                booking_date=booked,
                value_date=_day(row.valued, last) if row.valued else None,
                amount_cents=value,
                currency="EUR",
                counterparty=counterparty[:300] or None,
                reference=row.text()[:2000] or None,
                payment_kind=read_kind(names=[row.title]) if kind_first and value < 0 else None,
            )
        )
    return lines


def _named_ibans(rows: list[str]) -> dict[str, str]:
    """Return account name → IBAN from an overview like ``Girokonto   DE12 …   +100,00``."""
    names: dict[str, str] = {}
    for row in rows:
        match = _IBAN.search(row)
        name = " ".join(row[: match.start()].split()) if match else ""
        if match and len(name) <= 60 and _ACCOUNT_NAME.search(name) and not re.search(r"iban|\d{4}", name.lower()):
            names.setdefault(name.lower(), match.group().replace(" ", ""))
    return names


def _iban_above(rows: list[str], number: int, names: dict[str, str]) -> str | None:
    """Return the IBAN of the block that starts at row *number*: printed above it, or under its name in the overview."""
    above = [row for row in rows[max(0, number - 14) : number] if row.strip()][-8:]
    for row in reversed(above):
        text = " ".join(row.split()).lower()
        for name in sorted(names, key=len, reverse=True):
            if text.startswith(name) and not _IBAN.search(row):
                return names[name]
        if text.startswith(("visa", "kreditkarte", "mastercard")):
            return None
        match = _IBAN.search(row)
        if match and len(names) > 1:
            return match.group().replace(" ", "")
    return None


def _overview_row(rows: list[str]) -> tuple[int, int] | None:
    """Return (opening, closing) from a printed sum ``1.000,00 - 1.000,00 + 250,00 = 250,00`` (American Express)."""
    for row in rows:
        if re.search(r"\d,\d{2}\s*-\s+\d[\d.]*,\d{2}\s*\+\s+\d[\d.]*,\d{2}\s*=\s+\d[\d.]*,\d{2}", row):
            values = [abs(a.cents) for a in _amounts(row)]
            if len(values) >= 4 and values[0] - values[1] + values[2] == values[3]:
                return -values[0], -values[3]
    return None


def read_text(text: str) -> Statement:
    """Read the statement from the text that ``pdftotext -layout`` returns."""
    rows = text[:MAX_TEXT].replace("\f", "\n").split("\n")
    booked, balances = _scan(rows)
    result = Statement()
    if not booked:
        return result
    last = statement_end(text)
    names = _named_ibans(rows)
    position = 0
    while position < len(balances):
        start = balances[position]
        position += 1
        if start.kind == "closing":
            continue
        # The next closing balance ends the block; an opening one in between starts a new block.
        for offset, end in enumerate(balances[position:]):
            if end.kind == "opening":
                break
            inside = [row for number, row in booked if start.row < number < end.row]
            values = _prove(inside, start.cents, end.cents)
            lines = _to_lines(inside, values, last) if values else None
            if lines:
                iban = _iban_above(rows, start.row, names)
                result.blocks.append(Block(iban, lines, ambiguous=iban is None and len(names) > 1))
                position += offset + (0 if end.kind == "either" else 1)
                break
    if not result.blocks:
        everything = [row for _, row in booked]
        pairs = [(balances[0].cents, balances[-1].cents)] if len(balances) >= 2 else []
        overview = _overview_row(rows)
        # Some print the balances in one place, before or after all lines, and the newer one can come first.
        for opening, closing in [*pairs, *[(b, a) for a, b in pairs], *([overview] if overview else [])]:
            values = _prove(everything, opening, closing)
            lines = _to_lines(everything, values, last) if values else None
            if lines:
                result.blocks.append(Block(None, lines))
                break
    result.unproven = not result.blocks
    return result


def read_recognised_text(text: str) -> Statement:
    """Read the statement from the text that was recognised on a scan; the same balance check applies."""
    return read_text(_SCANNED_AMOUNT.sub(r"\1,\2", text))


def pdf_text(path: str | Path) -> str:
    """Return the text layer of a PDF with its layout; empty when it has none or cannot be read."""
    try:
        done = subprocess.run(  # noqa: S603  # nosec B603 B607 - fixed command, the path is one argument
            ["pdftotext", "-layout", "-enc", "UTF-8", "--", str(path), "-"],  # noqa: S607
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Could not read the text of a statement (%s)", type(exc).__name__)
        return ""
    return done.stdout.decode("utf-8", errors="replace") if done.returncode == 0 else ""


def read_pdf(path: str | Path) -> Statement:
    """Read the lines of a statement PDF; without a text layer or without proof there are none."""
    return read_text(pdf_text(path))
