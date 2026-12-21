"""EPC QR codes ("GiroCode") for paying a bill with a banking app (#1527).

The payload follows EPC069-12, version 002, character set 1 (UTF-8), SEPA credit transfer. DocuElevate only
draws the code; it never initiates a payment and never talks to a bank.
"""

from __future__ import annotations

from decimal import Decimal

from app.utils.document_facts import valid_iban

#: Longest beneficiary name and unstructured remittance text the standard allows.
MAX_NAME = 70
MAX_REMITTANCE = 140
#: Smallest and largest amount in cents (EUR 0.01 to EUR 999,999,999.99).
MIN_CENTS = 1
MAX_CENTS = 99_999_999_999
#: The whole payload may hold at most this many bytes.
MAX_PAYLOAD_BYTES = 331


class EpcPayloadError(ValueError):
    """The values cannot form a valid EPC QR payload; ``reason`` says which one."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def format_amount(cents: int) -> str:
    """Return ``EUR`` plus the amount with at most two decimals and no trailing zeros (``EUR1``, ``EUR12.3``)."""
    text = format(Decimal(cents) / 100, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"EUR{text}"


def _clean(value: str | None) -> str:
    return " ".join((value or "").split())


def epc_payload(
    *,
    name: str | None,
    iban: str | None,
    amount_cents: int | None,
    currency: str | None,
    remittance: str | None = None,
    bic: str | None = None,
    purpose: str | None = None,
) -> str:
    """Return the EPC QR payload, or raise :class:`EpcPayloadError` when a value is missing or invalid."""
    clean_name = _clean(name)
    if not clean_name:
        raise EpcPayloadError("missing_payee")
    clean_iban = valid_iban(iban) if iban else None
    if not iban:
        raise EpcPayloadError("missing_iban")
    if clean_iban is None:
        raise EpcPayloadError("invalid_iban")
    if amount_cents is None:
        raise EpcPayloadError("missing_amount")
    if (currency or "EUR").upper() != "EUR":
        raise EpcPayloadError("not_eur")
    if not MIN_CENTS <= amount_cents <= MAX_CENTS:
        raise EpcPayloadError("invalid_amount")
    lines = [
        "BCD",
        "002",
        "1",
        "SCT",
        _clean(bic).upper(),
        clean_name[:MAX_NAME],
        clean_iban,
        format_amount(amount_cents),
        _clean(purpose).upper()[:4],
        "",  # structured creditor reference; the remittance text below is used instead
        _clean(remittance)[:MAX_REMITTANCE],
    ]
    while lines and not lines[-1]:
        lines.pop()
    payload = "\n".join(lines)
    if len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise EpcPayloadError("too_long")
    return payload


def qr_svg_data_uri(payload: str) -> str:
    """Return the payload as a QR code (error correction level M) in an SVG data URI."""
    import segno

    qr = segno.make_qr(payload, error="m", boost_error=False, encoding="utf-8")
    return qr.svg_data_uri(scale=5, border=4)
