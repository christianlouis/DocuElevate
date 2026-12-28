"""Read the date and the price that Deutsche Post prints next to the matrix code of a digital stamp.

``IM 15.12.25 3,45`` (Internetmarke) and ``FRANKIT 0,95 EUR 15.12.25`` (franking machine) carry neither the word "date"
nor always a currency, so the AI often skipped them or read ``15.11.25`` as a day in 2015. The layout is fixed, so no AI
is needed. The price is postage that was already paid: it never becomes an open payment.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

_DAY = r"(?P<d>\d{2})\.(?P<m>\d{2})\.(?P<y>\d{4}|\d{2})"
_PRICE = r"(?P<euro>\d{1,3})[,.](?P<cent>\d{2})(?!\d)(?:\s*(?:€|EUR\b))?"
_INTERNETMARKE_RE = re.compile(rf"(?<!\w)IM\s+{_DAY}\s+{_PRICE}")
_FRANKIT_RES = (
    re.compile(rf"\bFRANKIT\b[^\n\d]{{0,20}}\s*{_DAY}\s+{_PRICE}", re.IGNORECASE),
    re.compile(rf"\bFRANKIT\b[^\n\d]{{0,20}}\s*{_PRICE}\s+{_DAY}", re.IGNORECASE),
)
# "IM" is also a German word in capitals, so something else of the stamp has to be there: its number or its name.
_STAMP_RE = re.compile(
    r"\b[0-9A-F]{2}\s?[0-9A-F]{4}\s?[0-9A-F]{4}\s?[0-9A-F]{2}\s?[0-9A-F]{4}\b|deutsche\s+post|gogreen|einschreiben|"
    r"internetmarke",
    re.IGNORECASE,
)
#: Digital stamps with a printed day exist since the turn of the century.
_FIRST_YEAR = 2000
#: A label or an envelope holds two addresses and the stamp. With more words it is a letter that shows its stamp.
_LABEL_WORDS = 50
#: The return address is printed on one line above the recipient: "Erika Muster, Lindenweg 3, 12345 Musterstadt".
_RETURN_ADDRESS_RE = re.compile(
    r"^[ \t]*(?P<name>[^\W\d_][^,\n]{2,80}?)[ \t]*,[^\n]{3,80},[ \t]*\d{5}[ \t]+[^\W\d_][^\n,]{1,60}$", re.MULTILINE
)


@dataclass(frozen=True)
class Postage:
    """What a digital stamp says."""

    day: dt.date
    cents: int
    quote: str

    @property
    def amount(self) -> str:
        """The price as the metadata writes amounts, e.g. ``3,45 EUR``."""
        return f"{self.cents // 100},{self.cents % 100:02d} EUR"


def find_postage(text: str | None) -> Postage | None:
    """Return date and price of the stamp in *text*, or None without one or with several that differ."""
    text = text or ""
    matches = list(_INTERNETMARKE_RE.finditer(text)) if _STAMP_RE.search(text) else []
    for pattern in _FRANKIT_RES:
        matches += pattern.finditer(text)
    found: dict[tuple[dt.date, int], Postage] = {}
    for match in matches:
        year = int(match["y"])
        try:
            day = dt.date(year if year > 99 else 2000 + year, int(match["m"]), int(match["d"]))
        except ValueError:
            continue
        cents = int(match["euro"]) * 100 + int(match["cent"])
        if day.year >= _FIRST_YEAR and cents:
            found[(day, cents)] = Postage(day, cents, " ".join(match[0].split()))
    return next(iter(found.values())) if len(found) == 1 else None


def is_postage_label(text: str | None) -> bool:
    """Whether the text is little more than a stamp and two addresses: a label or an envelope, not a letter."""
    return len(re.findall(r"[^\W\d_]{2,}", text or "")) <= _LABEL_WORDS


def return_address_name(text: str | None) -> str | None:
    """Return the name on the one-line return address of a label, or None without exactly one such name."""
    names = {" ".join(match["name"].split()) for match in _RETURN_ADDRESS_RE.finditer(text or "")}
    return names.pop() if len(names) == 1 else None


def _same_name(one: str, other: object) -> bool:
    """Whether both names share a word that is long enough to mean something."""
    words = [set(re.findall(r"[^\W\d_]{4,}", str(name or "").casefold())) for name in (one, other)]
    return bool(words[0] & words[1])


def apply_postage(metadata: dict[str, Any], text: str | None) -> bool:
    """Take date, price and sender of a postage label from its stamp; return whether *metadata* changed.

    A letter that merely shows its stamp is left alone: its own date and amounts count, and the day of the stamp is only
    suggested (:mod:`app.utils.date_candidates`).
    """
    from app.utils.metadata_prompt import filename_date, strip_date

    postage = find_postage(text)
    filename = metadata.get("filename")
    if postage is None or not is_postage_label(text) or postage.day > dt.date.today() + dt.timedelta(days=31):
        return False
    before = (filename, metadata.get("monetary_amounts"), metadata.get("correspondent"), metadata.get("absender"))
    if isinstance(filename, str) and filename and filename_date(filename) != postage.day.isoformat():
        metadata["filename"] = f"{postage.day.isoformat()}_{strip_date(filename)}".rstrip("_")
    metadata["monetary_amounts"] = [postage.amount]
    # The letter comes from the person or company of the return address. The AI often named the carrier, which printed the
    # stamp, or the recipient. A shorter or longer form of the same name stays.
    sender = return_address_name(text)
    if sender and not _same_name(sender, metadata.get("correspondent")):
        metadata["correspondent"] = metadata["absender"] = sender
    after = (metadata.get("filename"), metadata["monetary_amounts"], metadata.get("correspondent"))
    return before != (*after, metadata.get("absender"))
