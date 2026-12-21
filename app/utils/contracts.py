"""Contracts and fixed costs (#1531): group documents of one provider and one contract number.

When a contract, policy or price notice is filed, :func:`attach_document` either joins it to the owner's contract
with the same provider **and** the same reference number, or suggests a new contract. Matching never crosses
providers and never guesses: a document without a reference number does not start a contract. Dates and prices
come from the document's facts; an earlier price is kept in ``contract_prices``.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any

from sqlalchemy.orm import Session

from app.models import Contract, ContractDocument, ContractPrice, DocumentFact, FileRecord

logger = logging.getLogger(__name__)

#: Months per billing period, for the monthly total.
PERIOD_MONTHS = {"month": 1, "quarter": 3, "half_year": 6, "year": 12}
STATUSES = ("suggested", "active", "ended")
#: Words in ``document_type`` that mark a contract, a policy or a price notice.
_CONTRACT_TYPE_RE = re.compile(r"vertrag|contract|police|policy|versicherungsschein|preis|price|tarif", re.IGNORECASE)
_KEY_RE = re.compile(r"[^0-9a-z]+")
_LEGAL_FORMS = re.compile(r"\b(gmbh|ag|se|kg|ohg|ug|mbh|co|inc|ltd|llc|sarl|sa|eu|deutschland|germany)\b")


def provider_key(name: str | None) -> str:
    """Normalise a provider name for matching: lower case, no legal form, letters and digits only."""
    text = _LEGAL_FORMS.sub(" ", (name or "").lower())
    return _KEY_RE.sub("", text)


def reference_key(reference: str | None) -> str:
    """Normalise a contract or customer number: letters and digits only, lower case."""
    return _KEY_RE.sub("", (reference or "").lower())


def is_contract_document(metadata: dict[str, Any], facts: list[DocumentFact]) -> bool:
    """Return whether a document is a contract, a policy or a price notice."""
    if str(metadata.get("kommunikationsart") or "").strip().lower() == "vertrag":
        return True
    if _CONTRACT_TYPE_RE.search(str(metadata.get("document_type") or "")):
        return True
    return any(fact.kind in ("contract_end", "cancel_by", "price_change") for fact in facts)


def _provider(metadata: dict[str, Any]) -> str | None:
    for key in ("correspondent", "absender"):
        value = str(metadata.get(key) or "").strip()
        if value and value.lower() != "unknown":
            return value[:200]
    return None


def _apply_facts(db: Session, contract: Contract, record: FileRecord, facts: list[DocumentFact]) -> None:
    """Take dates and a new price from the facts of one document; keep the old price in the history."""
    if contract.source == "user" and contract.status != "suggested":
        # A person edited this contract: documents still join it, but never overwrite what they set.
        return
    for fact in sorted(facts, key=lambda f: (f.due_date or dt.date.min, f.id or 0)):
        if fact.kind == "cancel_by" and fact.due_date:
            contract.cancel_by = fact.due_date
        elif fact.kind == "contract_end" and fact.due_date:
            contract.renews_on = fact.due_date
        elif fact.kind == "price_change" and fact.amount_cents is not None:
            if contract.price_cents is not None and contract.price_cents != fact.amount_cents:
                until = fact.due_date - dt.timedelta(days=1) if fact.due_date else None
                db.add(
                    ContractPrice(
                        contract_id=contract.id,
                        price_cents=contract.price_cents,
                        currency=contract.currency,
                        period=contract.period,
                        valid_until=until,
                        file_id=record.id,
                    )
                )
            contract.price_cents = fact.amount_cents
            contract.currency = fact.currency or contract.currency or "EUR"


def attach_document(db: Session, record: FileRecord, metadata: dict[str, Any]) -> Contract | None:
    """Join *record* to its contract or suggest a new one; return the contract or ``None``.

    Idempotent: a document that already belongs to the contract is not added twice. The caller commits.
    """
    provider = _provider(metadata)
    ref_key = reference_key(str(metadata.get("reference_number") or ""))
    if not provider or not ref_key:
        return None
    facts = db.query(DocumentFact).filter(DocumentFact.file_id == record.id).all()
    prov_key = provider_key(provider)
    owner_filter = Contract.owner_id.is_(None) if record.owner_id is None else Contract.owner_id == record.owner_id
    contract = (
        db.query(Contract)
        .filter(owner_filter, Contract.provider_key == prov_key, Contract.reference_key == ref_key)
        .order_by(Contract.id)
        .first()
    )
    if contract is None:
        if not is_contract_document(metadata, facts):
            return None
        contract = Contract(
            owner_id=record.owner_id,
            provider=provider,
            provider_key=prov_key,
            reference=str(metadata.get("reference_number"))[:200],
            reference_key=ref_key,
            kind=str(metadata.get("document_type") or "")[:40] or None,
            status="suggested",
            source="ai",
        )
        db.add(contract)
        db.flush()
    linked = (
        db.query(ContractDocument.id)
        .filter(ContractDocument.contract_id == contract.id, ContractDocument.file_id == record.id)
        .first()
    )
    if linked is None:
        db.add(ContractDocument(contract_id=contract.id, file_id=record.id))
        _apply_facts(db, contract, record, facts)
    return contract


def monthly_cents(contract: Contract) -> float | None:
    """Return the contract's price per month in cents, or ``None`` without price or period."""
    months = PERIOD_MONTHS.get(contract.period or "")
    if contract.price_cents is None or not months:
        return None
    return contract.price_cents / months


def monthly_total(contracts: list[Contract]) -> int:
    """Sum of the monthly prices of the active contracts, in cents, rounded."""
    return round(sum(monthly_cents(c) or 0 for c in contracts if c.status == "active"))


def next_cancel_dates(contracts: list[Contract], today: dt.date, count: int = 3) -> list[Contract]:
    """The active contracts with the next cancel-by dates from *today* on."""
    upcoming = [c for c in contracts if c.status == "active" and c.cancel_by and c.cancel_by >= today]
    return sorted(upcoming, key=lambda c: c.cancel_by or today)[:count]


def merge_contracts(db: Session, keep: Contract, other: Contract) -> None:
    """Move the documents and price history of *other* into *keep* and delete *other*. The caller commits."""
    have = {fid for (fid,) in db.query(ContractDocument.file_id).filter(ContractDocument.contract_id == keep.id)}
    for link in db.query(ContractDocument).filter(ContractDocument.contract_id == other.id).all():
        if link.file_id in have:
            db.delete(link)
        else:
            link.contract_id = keep.id
    db.query(ContractPrice).filter(ContractPrice.contract_id == other.id).update(
        {ContractPrice.contract_id: keep.id}, synchronize_session=False
    )
    for field in ("price_cents", "currency", "period", "start_date", "renews_on", "cancel_by", "reference", "kind"):
        if getattr(keep, field) is None and getattr(other, field) is not None:
            setattr(keep, field, getattr(other, field))
    db.delete(other)


def ensure_cancel_fact(db: Session, contract: Contract) -> None:
    """Put the cancel-by date of an active contract into "Coming up" as a fact on its newest document.

    Nothing is added when one of its documents already has a cancel-by fact for that date. The caller commits.
    """
    if contract.status != "active" or contract.cancel_by is None:
        return
    file_ids = [
        fid
        for (fid,) in db.query(ContractDocument.file_id)
        .filter(ContractDocument.contract_id == contract.id)
        .order_by(ContractDocument.file_id.desc())
    ]
    if not file_ids:
        return
    exists = (
        db.query(DocumentFact.id)
        .filter(
            DocumentFact.file_id.in_(file_ids),
            DocumentFact.kind == "cancel_by",
            DocumentFact.due_date == contract.cancel_by,
        )
        .first()
    )
    if exists is None:
        db.add(
            DocumentFact(
                file_id=file_ids[0],
                owner_id=contract.owner_id,
                kind="cancel_by",
                due_date=contract.cancel_by,
                label=f"{contract.provider}: cancel by"[:200],
                status="open",
                source="user",
            )
        )


def contract_to_dict(db: Session, contract: Contract) -> dict[str, Any]:
    """Return the JSON shape of one contract with its documents and price history."""
    links = (
        db.query(
            ContractDocument.file_id, FileRecord.document_title, FileRecord.original_filename, FileRecord.created_at
        )
        .join(FileRecord, FileRecord.id == ContractDocument.file_id)
        .filter(ContractDocument.contract_id == contract.id)
        .order_by(FileRecord.created_at.desc(), ContractDocument.file_id.desc())
        .all()
    )
    prices = (
        db.query(ContractPrice)
        .filter(ContractPrice.contract_id == contract.id)
        .order_by(ContractPrice.valid_until.desc(), ContractPrice.id.desc())
        .all()
    )
    monthly = monthly_cents(contract)
    return {
        "id": contract.id,
        "provider": contract.provider,
        "kind": contract.kind,
        "reference": contract.reference,
        "price_cents": contract.price_cents,
        "currency": contract.currency,
        "period": contract.period,
        "monthly_cents": round(monthly) if monthly is not None else None,
        "start_date": contract.start_date.isoformat() if contract.start_date else None,
        "renews_on": contract.renews_on.isoformat() if contract.renews_on else None,
        "cancel_by": contract.cancel_by.isoformat() if contract.cancel_by else None,
        "status": contract.status,
        "documents": [
            {"id": fid, "title": title or name or f"#{fid}", "created_at": created.isoformat() if created else None}
            for fid, title, name, created in links
        ],
        "latest_document_id": links[0][0] if links else None,
        "price_history": [
            {
                "price_cents": p.price_cents,
                "currency": p.currency,
                "period": p.period,
                "valid_until": p.valid_until.isoformat() if p.valid_until else None,
            }
            for p in prices
        ],
    }
