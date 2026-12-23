"""Read and write amounts of money the way people type them (#1757)."""

import re

_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}
_NUMBER = re.compile(r"\d+(?:[.,' ]\d{3})*(?:[.,]\d{1,2})?|\d+[.,]\d{1,2}")
MAX_CENTS = 10**10


def parse_money(text: str) -> tuple[int, str] | None:
    """Return the cents and the currency of ``84,20``, ``1.234,56 €`` or ``USD 1,234.56``; EUR when none is named.

    A last separator with one or two digits behind it is the decimal separator; every other one groups thousands.
    Returns ``None`` for anything that is not exactly one amount.
    """
    text = " ".join(text.split())
    currency = "EUR"
    for symbol, code in _SYMBOLS.items():
        if symbol in text:
            text, currency = text.replace(symbol, " ", 1), code
            break
    else:
        named = re.search(r"(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])", text)
        if named:
            text, currency = text[: named.start()] + " " + text[named.end() :], named[0].upper()
    text = text.strip()
    if not _NUMBER.fullmatch(text):
        return None
    whole, separator, decimals = re.fullmatch(r"(.*?)(?:([.,])(\d{1,2}))?", text).groups()  # type: ignore[union-attr]
    cents = int(re.sub(r"\D", "", whole)) * 100 + (int(decimals.ljust(2, "0")) if separator else 0)
    return (cents, currency) if cents <= MAX_CENTS else None


def plain_money(cents: int, currency: str | None) -> str:
    """Return the stored form of an amount, e.g. ``1234.56 EUR``."""
    return f"{cents // 100}.{cents % 100:02d} {currency or 'EUR'}"
