"""Read and write amounts of money the way people type them (#1757)."""

import re

from app.utils.i18n import format_number

_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}
_NUMBER = re.compile(r"\d+(?:[.,' ]\d{3})*(?:[.,]\d{1,2})?")
MAX_CENTS = 10**10
MAX_LENGTH = 40


def parse_money(text: str) -> tuple[int, str] | None:
    """Return the cents and the currency of ``84,20``, ``1.234,56 €`` or ``USD 1,234.56``; EUR when none is named.

    A last separator with one or two digits behind it is the decimal separator; every other one groups thousands.
    Returns ``None`` for anything that is not exactly one amount.
    """
    text = " ".join(text.split())
    if len(text) > MAX_LENGTH:
        return None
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
    decimals = next((text[-size:] for size in (1, 2) if text[-size - 1 : -size] in (".", ",")), "")
    whole = text[: -len(decimals) - 1] if decimals else text
    cents = int(re.sub(r"\D", "", whole)) * 100 + int(decimals.ljust(2, "0"))
    return (cents, currency) if cents <= MAX_CENTS else None


def plain_money(cents: int, currency: str | None) -> str:
    """Return the stored form of an amount, e.g. ``1234.56 EUR``."""
    return f"{cents // 100}.{cents % 100:02d} {currency or 'EUR'}"


def shown_money(cents: int, currency: str | None, language: str) -> str:
    """Return an amount for people, e.g. ``1.234,56 €`` in German."""
    code = currency or "EUR"
    return f"{format_number(cents / 100, language)} {'€' if code == 'EUR' else code}"
