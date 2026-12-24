"""Which receipt belongs to which payment (#1606): fixed rules, no AI, no database.

Four rules run one after the other, each only on what the rules before left over:

1. ``reference``: the invoice number is in the payment text and the amount is equal.
2. ``iban``: the payment went to the IBAN on the document, same amount, at most 30 days from the due date.
3. ``similar``: same amount, at most 10 days apart, similar name.  Only a suggestion.
4. ``sum``: two to five receipts of one sender add up to the payment.  Only a suggestion.

A second scan of an invoice (same number, amount and date) does not take part.  The first two are certain, unless another payment or receipt fits about as well; then they are a suggestion too.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from itertools import combinations
from typing import Any

REFERENCE_DAYS = (-30, 180)  # an invoice is rarely paid before it is written
IBAN_DAYS = 30
SIMILAR_DAYS = 10
SUM_DAYS = (-3, 60)
SUM_MAX = 5
SUM_CANDIDATES = 12
#: A second candidate this many days farther away does not make the first one doubtful (monthly bills).
CLEAR_DAYS = 14
#: Shortest invoice number that proves something, and how many digits it needs.
MIN_NUMBER = 5
MIN_DIGITS = 4

#: Words that say nothing about who it is.
_COMMON = frozenset(
    "gmbh mbh ggmbh ag kg kgaa ohg ug gbr ev eg se inc ltd llc plc sarl co the and und der die das von vom zum zur fuer "
    "for deutschland germany deutsche deutscher europe europa international service services kundenservice online "
    "group holding bank rechnung invoice zahlung payment lastschrift kartenzahlung sepa beitrag herr frau "
    "sagt danke com net www visa debit".split()
)


def words(*texts: str | None) -> frozenset[str]:
    """Return the telling words of names: lower case, umlauts written out, without legal forms."""
    text = " ".join(t for t in texts if t).lower()
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(umlaut, plain)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return frozenset(w for w in re.findall(r"[a-z][a-z0-9]{2,}", text) if w not in _COMMON)


def similar(a: frozenset[str], b: frozenset[str]) -> bool:
    """Do two names share a word, or does a word of one start with a word of the other (``amazon``, ``amazonde``)?"""
    return any(x == y or (min(len(x), len(y)) >= 5 and (x.startswith(y) or y.startswith(x))) for x in a for y in b)


@dataclass(frozen=True)
class Payment:
    """One booked line; ``cents`` is negative for money that went out."""

    id: int
    day: date
    cents: int
    currency: str = "EUR"
    name: str | None = None
    text: str | None = None
    iban_key: str | None = None

    @cached_property
    def words(self) -> frozenset[str]:
        """The telling words of the counterparty and the payment text."""
        return words(self.name, self.text)


@dataclass(frozen=True)
class Receipt:
    """One document with an amount."""

    id: int
    amounts: frozenset[tuple[str, int]]  # (currency, cents), always positive
    day: date | None = None
    due: date | None = None
    names: tuple[str, ...] = ()
    numbers: tuple[str, ...] = ()
    iban_keys: frozenset[str] = frozenset()

    @cached_property
    def words(self) -> frozenset[str]:
        """The telling words of the sender and the payee."""
        return words(*self.names)

    @cached_property
    def patterns(self) -> tuple[re.Pattern[str], ...]:
        """The invoice numbers as patterns; banks break numbers with spaces and drop separators."""
        found = []
        for number in self.numbers:
            plain = re.sub(r"[^A-Z0-9]", "", number.upper())
            if len(plain) >= MIN_NUMBER and sum(c.isdigit() for c in plain) >= MIN_DIGITS:
                body = r"[\s./_-]*".join(re.escape(c) for c in plain)
                found.append(re.compile(rf"(?<![0-9]){body}(?![0-9])", re.IGNORECASE))
        return tuple(found)

    def distance(self, day: date) -> int | None:
        """Days between *day* and the due date or the document date, whichever is closer."""
        days = [abs((day - own).days) for own in (self.due, self.day) if own]
        return min(days) if days else None


@dataclass(frozen=True)
class Match:
    """A payment and its receipt; ``certain`` ones may be linked without asking."""

    payment_id: int
    receipt_id: int
    rule: str
    certain: bool


@dataclass
class _Board:
    """What is still free while the rules run."""

    payments: dict[int, Payment]
    receipts: dict[int, Receipt]
    refused: set[tuple[int, int]]
    matches: list[Match] = field(default_factory=list)

    def take(self, payment: int, receipts: Iterable[int], rule: str, certain: bool) -> None:
        self.payments.pop(payment, None)
        for receipt in receipts:
            self.receipts.pop(receipt, None)
            self.matches.append(Match(payment, receipt, rule, certain))


def _by_reference(payment: Payment, receipt: Receipt) -> int | None:
    if not payment.text or not any(p.search(payment.text) for p in receipt.patterns):
        return None
    if receipt.day is None:
        return receipt.distance(payment.day) or 0
    return (
        receipt.distance(payment.day)
        if REFERENCE_DAYS[0] <= (payment.day - receipt.day).days <= REFERENCE_DAYS[1]
        else None
    )


def _by_iban(payment: Payment, receipt: Receipt) -> int | None:
    if payment.cents >= 0 or not payment.iban_key or payment.iban_key not in receipt.iban_keys:
        return None
    day = receipt.due or receipt.day
    distance = abs((payment.day - day).days) if day else None
    return distance if distance is not None and distance <= IBAN_DAYS else None


def _by_name(payment: Payment, receipt: Receipt) -> int | None:
    distance = receipt.distance(payment.day)
    if payment.cents >= 0 or distance is None or distance > SIMILAR_DAYS:
        return None
    return distance if similar(payment.words, receipt.words) else None


def _pairs(board: _Board, rule: str, test: Callable[[Payment, Receipt], int | None], can_be_certain: bool) -> None:
    by_amount: dict[tuple[str, int], list[Receipt]] = defaultdict(list)
    for receipt in board.receipts.values():
        for amount in receipt.amounts:
            by_amount[amount].append(receipt)
    fits = []
    for payment in board.payments.values():
        for receipt in by_amount.get((payment.currency, abs(payment.cents)), ()):
            if (payment.id, receipt.id) in board.refused:
                continue
            distance = test(payment, receipt)
            if distance is not None:
                # Money that went out first: a refund of the same invoice names the same number.
                fits.append((payment.cents > 0, distance, payment.id, receipt.id))
    fits.sort()
    around: dict[tuple[str, int], list[tuple[bool, int, int, int]]] = defaultdict(list)
    for fit in fits:
        around["payment", fit[2]].append(fit)
        around["receipt", fit[3]].append(fit)
    for incoming, distance, payment_id, receipt_id in fits:
        if payment_id not in board.payments or receipt_id not in board.receipts:
            continue
        rivals = [
            other
            for side, other, p, r in around["payment", payment_id] + around["receipt", receipt_id]
            if side == incoming and (p, r) != (payment_id, receipt_id) and other - distance < CLEAR_DAYS
        ]
        board.take(payment_id, [receipt_id], rule, can_be_certain and not rivals)


def _sums(board: _Board) -> None:
    for payment in sorted(board.payments.values(), key=lambda p: p.id):
        if payment.cents >= 0:
            continue
        near = []
        for receipt in board.receipts.values():
            if len(receipt.amounts) != 1 or receipt.day is None or (payment.id, receipt.id) in board.refused:
                continue
            currency, cents = next(iter(receipt.amounts))
            if currency != payment.currency or not 0 < cents < -payment.cents:
                continue
            if SUM_DAYS[0] <= (payment.day - receipt.day).days <= SUM_DAYS[1] and similar(payment.words, receipt.words):
                near.append((receipt.id, cents))
        if not 2 <= len(near) <= SUM_CANDIDATES:
            continue
        found = [
            group
            for size in range(2, min(SUM_MAX, len(near)) + 1)
            for group in combinations(near, size)
            if sum(cents for _, cents in group) == -payment.cents
        ]
        if len(found) == 1:
            board.take(payment.id, [receipt_id for receipt_id, _ in found[0]], "sum", False)


def copies(receipts: Iterable[Receipt]) -> dict[int, int]:
    """Map a second scan of an invoice to the first one: same invoice number, amounts and date."""
    first: dict[tuple[Any, ...], int] = {}
    found = {}
    for receipt in sorted(receipts, key=lambda r: r.id):
        if not receipt.patterns or not receipt.amounts or receipt.day is None:
            continue
        # The first number is the document's own; the others can be a customer number.
        key = (receipt.patterns[0].pattern, receipt.amounts, receipt.day)
        if first.setdefault(key, receipt.id) != receipt.id:
            found[receipt.id] = first[key]
    return found


def match(
    payments: Iterable[Payment], receipts: Iterable[Receipt], refused: Iterable[tuple[int, int]] = ()
) -> list[Match]:
    """Run the rules and return what fits.  *refused* holds (payment, receipt) pairs the person said no to."""
    usable = {r.id: r for r in receipts if r.amounts}
    # A second scan of the same invoice must not make the first one doubtful.
    for copy in copies(usable.values()):
        del usable[copy]
    board = _Board({p.id: p for p in payments if p.cents}, usable, set(refused))
    _pairs(board, "reference", _by_reference, True)
    _pairs(board, "iban", _by_iban, True)
    _pairs(board, "similar", _by_name, False)
    _sums(board)
    return board.matches
