"""How a payment left the account: by standing order, by a transfer, or collected by direct debit.

Only what the bank itself says about a booking counts: its German booking code (GVC), its ISO 20022 code or the name of
the booking.  Anything else stays unknown, because a reminder to change a standing order must never rest on a guess.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

STANDING_ORDER = "standing_order"
TRANSFER = "transfer"
DIRECT_DEBIT = "direct_debit"
KINDS = (STANDING_ORDER, TRANSFER, DIRECT_DEBIT)
#: The kinds whose amount the person has to change on their own.
PAID_BY_HAND = (STANDING_ORDER, TRANSFER)

#: Codes of money that went out.  117 and STDO come first: a standing order is also a credit transfer.
_CODES = (
    (STANDING_ORDER, frozenset({"117", "STDO"})),
    (DIRECT_DEBIT, frozenset({"104", "105", "195", "197", "RDDT", "ESDD", "BBDD"})),
    (TRANSFER, frozenset({"116", "118", "119", "177", "191", "ICDT", "IRCT", "ESCT"})),
)
#: Money sent back is neither of the three.
_RETURNED = re.compile(r"r(?:ü|ue)ck|retoure|storno|return|reversal|refund", re.IGNORECASE)
_NAMES = (
    (STANDING_ORDER, re.compile(r"dauerauftrag|standing order", re.IGNORECASE)),
    (DIRECT_DEBIT, re.compile(r"lastschrift|direct debit", re.IGNORECASE)),
    (TRANSFER, re.compile(r"(?:ü|ue)berweisung|(?:credit|outgoing|instant) transfer", re.IGNORECASE)),
)


def read_kind(codes: Iterable[Any] = (), names: Iterable[Any] = ()) -> str | None:
    """Return the kind of a payment that left the account, or None when the bank does not say.

    Args:
        codes: Booking codes such as ``117``, ``ICDT-STDO`` or ``NSTO+117+9310``.
        names: What the bank calls the booking, such as ``DAUERAUFTRAG``.  Never the purpose the payer typed.
    """
    found = {part for code in codes for part in re.split(r"[^A-Z0-9]+", str(code or "").upper())}
    for kind, known in _CODES:
        if found & known:
            return kind
    text = " ".join(str(name) for name in names if name)
    if _RETURNED.search(text):
        return None
    return next((kind for kind, pattern in _NAMES if pattern.search(text)), None)
