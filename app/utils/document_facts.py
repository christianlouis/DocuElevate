"""Document facts (#1523): validate what the model found and keep it per document.

A fact is something the reader must do or know by a date: a payment, a deadline, an appointment or a
contract term. The model proposes facts inside the metadata JSON (``facts``). Everything it writes is
checked here; anything doubtful is dropped. No fact content is written to a log line.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.orm import Session

from app.models import DocumentFact, FileRecord
from app.utils.deadline_rules import Basis
from app.utils.deadline_rules import load as load_basis
from app.utils.encryption import decrypt_value, encrypt_value

logger = logging.getLogger(__name__)

KINDS = ("payment_due", "deadline", "appointment", "contract_end", "cancel_by", "price_change")
STATUSES = ("open", "done", "dismissed")
# Communication types that never produce facts.
NO_FACT_COMMUNICATION = {"werbung", "newsletter"}
# A date this many days in the past is stored as done, so old scans do not flood the list.
STALE_AFTER_DAYS = 30
MAX_FACTS_PER_DOCUMENT = 20

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_IBAN_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")


def valid_iban(value: Any) -> str | None:
    """Return the IBAN without spaces in upper case when it passes the mod-97 check, else ``None``."""
    if not isinstance(value, str):
        return None
    iban = re.sub(r"\s+", "", value).upper()
    if not _IBAN_RE.match(iban):
        return None
    digits = "".join(str(int(char, 36)) for char in iban[4:] + iban[:4])
    return iban if int(digits) % 97 == 1 else None


def _date(value: Any) -> dt.date | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.date.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if 1990 <= parsed.year <= 2100 else None


def _amount_cents(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        cents = int(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return None
    return cents if 0 <= cents <= 10**10 else None


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned[:limit] or None


def facts_allowed(metadata: dict[str, Any]) -> bool:
    """Return ``False`` for advertising and newsletters."""
    kind = str(metadata.get("kommunikationsart") or "").strip().lower()
    return kind not in NO_FACT_COMMUNICATION


def parse_facts(raw: Any) -> list[dict[str, Any]]:
    """Validate the ``facts`` list of a model answer and return only the facts that pass.

    Unknown kinds, impossible dates, a payment amount without currency and invalid IBANs are dropped.
    Only counts are logged, never content.
    """
    if not isinstance(raw, list):
        return []
    facts: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    dropped = 0
    for item in raw[:MAX_FACTS_PER_DOCUMENT]:
        fact = _parse_fact(item) if isinstance(item, dict) else None
        if fact is None:
            dropped += 1
            continue
        key = (fact["kind"], fact["due_date"], fact["amount_cents"], fact["payee"])
        if key in seen:
            continue
        seen.add(key)
        facts.append(fact)
    if dropped:
        logger.info("Dropped %d invalid document fact(s) from the model answer", dropped)
    return facts


def _parse_fact(item: dict[str, Any]) -> dict[str, Any] | None:
    kind = item.get("kind")
    if kind not in KINDS:
        return None
    due = _date(item.get("due_date"))
    if item.get("due_date") not in (None, "") and due is None:
        return None
    basis = item.get("basis") if isinstance(item.get("basis"), Basis) else None
    if due is None and kind != "payment_due" and basis is None:
        return None
    cents = _amount_cents(item.get("amount_cents"))
    currency = _text(item.get("currency"), 3)
    currency = currency.upper() if currency else None
    if currency is not None and not _CURRENCY_RE.match(currency):
        return None
    if cents is not None and currency is None:
        return None
    if cents is None:
        currency = None
    iban = None
    if item.get("iban"):
        iban = valid_iban(item.get("iban"))
        if iban is None:
            return None
    label = _text(item.get("label"), 200)
    if not label:
        return None
    confidence = item.get("confidence")
    return {
        "kind": kind,
        "due_date": due,
        "amount_cents": cents,
        "currency": currency,
        "payee": _text(item.get("payee"), 200),
        "iban": iban,
        "payment_reference": _text(item.get("payment_reference"), 200),
        "label": label,
        "evidence": _text(item.get("evidence"), 300),
        "basis": basis.dump() if basis else None,
        "confidence": min(max(int(confidence), 0), 100)
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
        else None,
    }


def _identity(kind: str, due: dt.date | None, cents: int | None) -> tuple[Any, ...]:
    return (kind, due, cents)


def replace_ai_facts(db: Session, record: FileRecord, facts: list[dict[str, Any]], today: dt.date | None = None) -> int:
    """Store the facts of a fresh extraction for ``record`` and return how many were added.

    Open facts with ``source = ai`` are replaced. Facts a person created or edited (``source = user``) and
    facts marked done or dismissed stay as they are, and the model's version of them is not added again.
    The same fact found again still counts as opened again by a person.
    """
    today = today or dt.date.today()
    kept = [
        fact
        for fact in db.query(DocumentFact).filter(DocumentFact.file_id == record.id).all()
        if not (fact.source == "ai" and fact.status == "open")
    ]
    old = db.query(DocumentFact).filter(
        DocumentFact.file_id == record.id, DocumentFact.source == "ai", DocumentFact.status == "open"
    )
    replaced = old.with_entities(
        DocumentFact.kind, DocumentFact.due_date, DocumentFact.amount_cents, DocumentFact.reopened_at
    ).all()
    old.delete(synchronize_session=False)
    known = {_identity(fact.kind, fact.due_date, fact.amount_cents) for fact in kept}
    reopened = {_identity(kind, due, cents): at for kind, due, cents, at in replaced if at is not None}
    stale_before = today - dt.timedelta(days=STALE_AFTER_DAYS)
    added = 0
    for fact in facts:
        if _identity(fact["kind"], fact["due_date"], fact["amount_cents"]) in known:
            continue
        stale = fact["due_date"] is not None and fact["due_date"] < stale_before
        db.add(
            DocumentFact(
                file_id=record.id,
                owner_id=record.owner_id,
                **{key: value for key, value in fact.items() if key != "iban"},
                iban=encrypt_value(fact["iban"]) if fact["iban"] else None,
                status="done" if stale else "open",
                source="ai",
                reopened_at=reopened.get(_identity(fact["kind"], fact["due_date"], fact["amount_cents"])),
            )
        )
        added += 1
    db.commit()
    from app.utils.upcoming import invalidate_upcoming_counts

    invalidate_upcoming_counts(record.owner_id)
    return added


def retire_scan_facts(db: Session, file_id: int) -> int:
    """Dismiss the open dates and payments read from a scan that was split: its letters bring the same ones again.

    What a person entered or changed stays. The caller commits.
    """
    return (
        db.query(DocumentFact)
        .filter(DocumentFact.file_id == file_id, DocumentFact.source == "ai", DocumentFact.status == "open")
        .update(
            {DocumentFact.status: "dismissed", DocumentFact.resolved_at: dt.datetime.now(dt.timezone.utc)},
            synchronize_session=False,
        )
    )


def only_payment(db: Session, file_id: int) -> DocumentFact | None:
    """Return the open payment of a document when there is exactly one, so that nobody has to guess which is meant."""
    facts = db.query(DocumentFact).filter_by(file_id=file_id, kind="payment_due", status="open").limit(2).all()
    return facts[0] if len(facts) == 1 else None


def paid_by_bank(db: Session, file_id: int) -> DocumentFact | None:
    """Return the latest payment of a document that a line of the bank statement closed (#1939)."""
    return (
        db.query(DocumentFact)
        .filter(DocumentFact.file_id == file_id, DocumentFact.status == "done", DocumentFact.paid_on.isnot(None))
        .order_by(DocumentFact.paid_on.desc(), DocumentFact.id.desc())
        .first()
    )


def fact_to_dict(fact: DocumentFact, *, owner_view: bool = True) -> dict[str, Any]:
    """Return the JSON shape the API uses.

    The IBAN is decrypted only when *owner_view* is true, that is for the document's owner; ``can_pay`` says
    whether the payment dialog (#1527) may be offered. ``paid_on`` comes from the owner's bank statement, so
    nobody else gets it. ``calculated`` marks a date that DocuElevate worked out by a rule (#1942).
    """
    return {
        "id": fact.id,
        "file_id": fact.file_id,
        "kind": fact.kind,
        "due_date": fact.due_date.isoformat() if fact.due_date else None,
        "amount_cents": fact.amount_cents,
        "currency": fact.currency,
        "payee": fact.payee,
        "iban": decrypt_value(fact.iban) if fact.iban and owner_view else None,
        "can_pay": owner_view and fact.kind == "payment_due" and fact.status == "open",
        "payment_reference": fact.payment_reference,
        "label": fact.label,
        "evidence": fact.evidence,
        "calculated": load_basis(fact.basis) is not None and fact.due_date is not None,
        "confidence": fact.confidence,
        "status": fact.status,
        "paid_on": fact.paid_on.isoformat() if fact.paid_on and owner_view else None,
        "source": fact.source,
        "created_at": fact.created_at.isoformat() if fact.created_at else None,
        "resolved_at": fact.resolved_at.isoformat() if fact.resolved_at else None,
    }
