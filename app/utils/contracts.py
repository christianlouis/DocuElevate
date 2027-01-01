"""Contracts and fixed costs (#1531): group documents of one provider and one contract number.

When a contract, policy or price notice is filed, :func:`attach_document` either joins it to the owner's contract
with the same provider **and** the same reference number, or suggests a new contract. Matching never crosses
providers and never guesses: a document without a reference number does not start a contract, nor does a ticket or
voucher (#1903). Contracts that look alike are only reported (:func:`same_contract`); a person merges them, and can
undo it: the other row stays, with the status ``merged``, and leads later letters to the contract it went into. Dates
and prices come from the document's facts; an earlier price is kept in ``contract_prices``.
"""

from __future__ import annotations

import datetime as dt
import difflib
import json
import logging
import re
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Contract,
    ContractDocument,
    ContractPrice,
    ContractReview,
    DocumentFact,
    FileRecord,
    LetterDraft,
)

logger = logging.getLogger(__name__)

#: Months per billing period, for the monthly total.
PERIOD_MONTHS = {"month": 1, "quarter": 3, "half_year": 6, "year": 12}
#: ``dismissed``: a person said this is no contract. The row stays, so that its number is not suggested again.
#: ``replaced``: a suggestion that the look at all letters of the sender did not confirm.
STATUSES = ("suggested", "active", "ended", "dismissed", "replaced")
#: A person merged this row into another one. Only :func:`merge_contracts` sets it.
MERGED = "merged"
#: Contracts that are none: other parts of the app leave them out.
HIDDEN_STATUSES = ("dismissed", "replaced", MERGED)
OPEN_STATUSES = ("suggested", "active")
#: Words in ``document_type`` that mark a contract, a policy or a price notice.
_CONTRACT_TYPE_RE = re.compile(r"vertrag|contract|police|policy|versicherungsschein|preis|price|tarif", re.IGNORECASE)
#: Kinds of documents that are used once: they have a number and a last day, but are no contract (#1903).
#: ``gutsche`` also finds a kind that was cut off after 40 characters, and never a "Gutschrift".
_ONE_OFF_RE = re.compile(
    r"ticket|fahrkarte|fahrschein|flugschein|eintrittskarte|bordkarte|boarding\s?pass"
    r"|gutsche|voucher|gift\s?card|geschenkkarte",
    re.IGNORECASE,
)
#: Kinds of documents that carry a number of their own: an invoice, an offer or an application is no contract yet.
_SINGLE_RE = re.compile(
    r"rechnung|invoice|quittung|receipt|\bbill\b|angebot|\boffer\b|\bquote|antrag|application"
    r"|geschäftsbedingungen|terms (and|&) conditions|\bagb\b",
    re.IGNORECASE,
)
#: Words that make it a contract all the same, such as a "Deutschlandticket-Abonnement".
_LASTING_RE = re.compile(
    r"vertrag|contract|police|policy|versicherungsschein|tarif|subscription|abonnement|\babo\b"
    r"|(deutschland|job|monats|jahres|semester|saison)-?ticket|season\s?ticket",
    re.IGNORECASE,
)
#: A few letters in front of a long number: "L 1234567" and "1234567" may be one number.
_LETTERS_RE = re.compile(r"[a-z]{1,3}(?=\d{6,}$)")
_KEY_RE = re.compile(r"[^0-9a-z]+")
_LEGAL_FORMS = re.compile(r"\b(gmbh|ag|se|kg|ohg|ug|mbh|co|inc|ltd|llc|sarl|sa|eu|deutschland|germany)\b")


def provider_key(name: str | None) -> str:
    """Normalise a provider name for matching: lower case, no legal form, letters and digits only."""
    text = _LEGAL_FORMS.sub(" ", (name or "").lower())
    return _KEY_RE.sub("", text)


def reference_key(reference: str | None) -> str:
    """Normalise a contract or customer number: letters and digits only, lower case."""
    return _KEY_RE.sub("", (reference or "").lower())


def is_one_off(document_type: str | None) -> bool:
    """Return whether a kind of document is a ticket, voucher or gift card: used once, not a contract."""
    text = str(document_type or "")
    return bool(_ONE_OFF_RE.search(text)) and not _LASTING_RE.search(text)


def is_contract_document(metadata: dict[str, Any], facts: list[DocumentFact]) -> bool:
    """Return whether a document is a contract, a policy or a price notice."""
    kind = str(metadata.get("document_type") or "")
    if is_one_off(kind) or _SINGLE_RE.search(kind):
        return False
    if str(metadata.get("kommunikationsart") or "").strip().lower() == "vertrag":
        return True
    if _CONTRACT_TYPE_RE.search(kind):
        return True
    return any(fact.kind in ("contract_end", "cancel_by", "price_change") for fact in facts)


def _provider(metadata: dict[str, Any]) -> str | None:
    for key in ("correspondent", "absender"):
        value = str(metadata.get(key) or "").strip()
        if value and value.lower() != "unknown":
            return value[:200]
    return None


def _next_price_day(db: Session, contract: Contract, fact: DocumentFact) -> dt.date | None:
    """Return the first day after *fact* on which another letter of the contract names a price, if there is one."""
    if fact.due_date is None:
        return None
    row = (
        db.query(DocumentFact.due_date)
        .join(ContractDocument, ContractDocument.file_id == DocumentFact.file_id)
        .filter(
            ContractDocument.contract_id == contract.id,
            DocumentFact.file_id != fact.file_id,
            DocumentFact.kind == "price_change",
            DocumentFact.status != "dismissed",
            DocumentFact.amount_cents.isnot(None),
            DocumentFact.due_date > fact.due_date,
        )
        .order_by(DocumentFact.due_date)
        .first()
    )
    return row[0] if row else None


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
            later = _next_price_day(db, contract, fact)
            if later is not None:
                # An older letter that arrives after a newer one is history, not the price of today.
                if contract.price_cents != fact.amount_cents:
                    db.add(
                        ContractPrice(
                            contract_id=contract.id,
                            price_cents=fact.amount_cents,
                            currency=fact.currency or contract.currency,
                            period=contract.period,
                            valid_until=later - dt.timedelta(days=1),
                            file_id=record.id,
                        )
                    )
                continue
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


def same_number(one: str | None, other: str | None) -> bool:
    """Return whether two normalised numbers differ only in a few leading letters that one of them lacks.

    Two numbers with different letters stay apart: they may be two contracts.
    """
    if not one or not other or one == other:
        return False
    return _LETTERS_RE.sub("", one) == other or _LETTERS_RE.sub("", other) == one


def _fits(one: str | None, other: str | None) -> bool:
    """Return whether one of two normalised provider names begins with the other."""
    return bool(one and other) and (str(one).startswith(str(other)) or str(other).startswith(str(one)))


def _long_words(name: str | None) -> set[str]:
    return {word for word in re.findall(r"[^\W\d_]+", (name or "").lower()) if len(word) > 3}


def _same_name(one: str | None, other: str | None) -> bool:
    keys = provider_key(one), provider_key(other)
    return min(map(len, keys)) > 7 and difflib.SequenceMatcher(None, *keys).ratio() >= 0.92


def _looks_the_same(one: Contract, other: Contract) -> bool:
    """Return whether two contracts of one owner are probably one, found twice.

    A customer number or a price alone is not enough: one customer may have electricity and water, or two phones.
    """
    if one.project_id and other.project_id and one.project_id != other.project_id:
        return False
    if one.provider_key == other.provider_key and same_number(one.reference_key, other.reference_key):
        return True
    if not one.category or one.category != other.category:
        return False
    numbers, others = known_numbers(one), known_numbers(other)
    if any(len(number) > 3 for number in numbers & others):
        return bool(_long_words(one.name) & _long_words(other.name))
    if (numbers and others) or not _same_name(one.name, other.name):
        return False
    same_price = one.price_cents is not None and (one.price_cents, one.period) == (other.price_cents, other.period)
    return same_price or _fits(one.provider_key, other.provider_key)


def same_contract(contracts: list[Contract]) -> dict[int, Contract]:
    """Map the id of each open contract that is probably listed twice to the contract it could be merged into.

    Only contracts of one owner are compared. The one a person confirmed or edited is kept, otherwise the older one.
    """
    found: dict[int, Contract] = {}
    kept: dict[str | None, list[Contract]] = {}
    rows = [contract for contract in contracts if contract.status in OPEN_STATUSES]
    for contract in sorted(rows, key=lambda c: (c.status != "active", c.source != "user", c.id)):
        mine = kept.setdefault(contract.owner_id, [])
        twin = next((one for one in mine if _looks_the_same(one, contract)), None)
        if twin is None:
            mine.append(contract)
        else:
            found[contract.id] = twin
    return found


def root_of(db: Session, contract: Contract) -> Contract:
    """Return the contract that *contract* was merged into, or itself."""
    seen: set[int] = set()
    while contract.status == MERGED and contract.merged_into_id and int(contract.id) not in seen:
        seen.add(int(contract.id))
        into = db.get(Contract, contract.merged_into_id)
        if into is None:
            break
        contract = into
    return contract


def _merged_contract(db: Session, contracts: Any, record: FileRecord, ref_key: str) -> Contract | None:
    """Return the contract that already holds a document with this number.

    That happens after a person merged two contracts: later letters with the old number belong to the merged one.
    """
    rows = (
        contracts.join(ContractDocument, ContractDocument.contract_id == Contract.id)
        .join(FileRecord, FileRecord.id == ContractDocument.file_id)
        .filter(FileRecord.id != record.id, FileRecord.ai_metadata.isnot(None))
        .order_by(Contract.id)
        .with_entities(Contract.id, FileRecord.ai_metadata)
    )
    for contract_id, raw in rows:
        try:
            metadata = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(metadata, dict) and reference_key(str(metadata.get("reference_number") or "")) == ref_key:
            return db.get(Contract, contract_id)
    return None


def known_numbers(contract: Contract) -> set[str]:
    """Return all numbers of a contract, normalised."""
    try:
        more = json.loads(contract.numbers or "[]")
    except ValueError:
        more = []
    keys = {reference_key(str(one)) for one in more} if isinstance(more, list) else set()
    return (keys | {str(contract.reference_key or "")}) - {""}


def _by_number(contracts: list[Contract], reference: str, ref_key: str) -> list[Contract]:
    """Return the contracts with this number, those with exactly this one first choice."""
    exact = [one for one in contracts if one.reference_key == ref_key]
    if exact:
        return exact
    parts = {ref_key, *(reference_key(part) for part in re.split(r"[,;|]", reference))} - {""}
    return [one for one in contracts if parts & known_numbers(one)]


def _found_by_review(db: Session, owner_id: str | None) -> bool:
    """Are this person's contracts found by the AI, which looks at new letters every night?"""
    if not settings.contract_review_ai_enabled:
        return False
    mine = ContractReview.owner_id.is_(None) if owner_id is None else ContractReview.owner_id == owner_id
    return (
        db.query(ContractReview.id).filter(mine, ContractReview.state == "done", ContractReview.max_file_id > 0).first()
        is not None
    )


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
    contracts = db.query(Contract).filter(owner_filter, Contract.provider_key == prov_key)
    shown = contracts.filter(Contract.status != "replaced").order_by(Contract.id).all()
    same = _by_number(shown, str(metadata.get("reference_number") or ""), ref_key)
    same = list({int(one.id): one for one in (root_of(db, one) for one in same)}.values())
    if len(same) > 1:
        return None  # a customer number for several contracts: the letter alone does not say which one
    contract = same[0] if same else None
    if contract is None:
        contract = _merged_contract(db, contracts, record, ref_key)
        contract = root_of(db, contract) if contract else None
    if contract is None:
        if not is_contract_document(metadata, facts) or _found_by_review(db, record.owner_id):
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
    """Sum of the monthly prices of the active contracts in euros, in cents, rounded. Other currencies are left out."""
    active = [c for c in contracts if c.status == "active" and (c.currency or "EUR") == "EUR"]
    return round(sum(monthly_cents(c) or 0 for c in active))


def next_cancel_dates(contracts: list[Contract], today: dt.date, count: int = 3) -> list[Contract]:
    """The active contracts with the next cancel-by dates from *today* on."""
    upcoming = [c for c in contracts if c.status == "active" and c.cancel_by and c.cancel_by >= today]
    return sorted(upcoming, key=lambda c: c.cancel_by or today)[:count]


#: What the kept contract takes from the other one where it has nothing itself.
_MERGE_FIELDS = (
    "price_cents",
    "currency",
    "period",
    "payment_kind",
    "start_date",
    "renews_on",
    "cancel_by",
    "reference",
    "kind",
    "name",
    "category",
    "holder",
    "project_id",
    "ended_on",
    "cancelled_on",
    "person_key",
    "withdraw_until",
)
#: These belong together: half of the one and half of the other contract would compute a wrong date.
_TERM_FIELDS = ("term_months", "notice_count", "notice_unit", "renewal_months")


def _plain(value: Any) -> Any:
    return value.isoformat() if isinstance(value, dt.date) else value


def merge_contracts(db: Session, keep: Contract, other: Contract) -> None:
    """Put the documents, prices and drafts of *other* into *keep* and take *other* off the list.

    *other* stays stored with the status ``merged`` and its own documents and numbers: later letters find their way
    through it, and :func:`unmerge_contract` can take everything back. The caller commits.
    """

    def files_of(contract: Contract) -> set[int]:
        rows = db.query(ContractDocument.file_id).filter(ContractDocument.contract_id == contract.id)
        return {int(file_id) for (file_id,) in rows}

    def move(model: Any) -> list[int]:
        ids = [int(i) for (i,) in db.query(model.id).filter(model.contract_id == other.id)]
        db.query(model).filter(model.id.in_(ids)).update({model.contract_id: keep.id}, synchronize_session=False)
        return ids

    files = sorted(files_of(other) - files_of(keep))
    db.add_all(ContractDocument(contract_id=keep.id, file_id=file_id) for file_id in files)
    undo: dict[str, Any] = {
        "status": other.status,
        "files": files,
        "prices": move(ContractPrice),
        "drafts": move(LetterDraft),
        "numbers": sorted(known_numbers(other) - known_numbers(keep)),
        "fields": {},
    }
    numbers = sorted((known_numbers(keep) | known_numbers(other)) - {keep.reference_key or other.reference_key})
    keep.numbers = json.dumps(numbers) if numbers else keep.numbers
    has_terms = any(getattr(keep, name) is not None for name in _TERM_FIELDS)
    for name in _MERGE_FIELDS if has_terms else (*_MERGE_FIELDS, *_TERM_FIELDS):
        value = getattr(other, name)
        if getattr(keep, name) is None and value is not None:
            setattr(keep, name, value)
            undo["fields"][name] = _plain(value)
    if keep.status == "suggested" and other.status == "active":  # what runs does not become unclear by a merge
        keep.status, keep.decided_at = "active", other.decided_at
        undo["raised"] = True
    other.status, other.merged_into_id = MERGED, keep.id
    other.merge_undo = json.dumps(undo, ensure_ascii=False)


def unmerge_contract(db: Session, other: Contract) -> None:
    """Take a merge back: *other* is on the list again with what it had. The caller commits.

    What *keep* got after the merge stays there, such as a value a person changed.
    """
    undo = json.loads(str(other.merge_undo or "{}"))
    keep = db.get(Contract, other.merged_into_id) if other.merged_into_id else None
    if keep is not None:
        db.query(ContractDocument).filter(
            ContractDocument.contract_id == keep.id, ContractDocument.file_id.in_(undo.get("files", []))
        ).delete(synchronize_session=False)
        for model, ids in ((ContractPrice, undo.get("prices", [])), (LetterDraft, undo.get("drafts", []))):
            db.query(model).filter(model.id.in_(ids), model.contract_id == keep.id).update(
                {model.contract_id: other.id}, synchronize_session=False
            )
        for name, value in undo.get("fields", {}).items():
            if _plain(getattr(keep, name)) == value:
                setattr(keep, name, None)
        numbers = sorted(known_numbers(keep) - set(undo.get("numbers", [])) - {keep.reference_key})
        keep.numbers = json.dumps(numbers) if numbers else None
        if undo.get("raised") and keep.status == "active":
            keep.status, keep.decided_at = "suggested", None
    other.status = undo.get("status") or "suggested"
    other.merged_into_id = other.merge_undo = None


def ensure_cancel_fact(db: Session, contract: Contract) -> None:
    """Put the cancel-by date of an active contract into "Coming up" as a fact on its newest document.

    Nothing is added when one of its documents already has a cancel-by fact for that date. The caller commits.
    A date computed from terms moves on with every renewal, so :mod:`app.services.contract_dates` keeps it instead.
    """
    if contract.status != "active" or contract.cancel_by is None or contract.notice_count is not None:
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
    merged = (
        db.query(Contract.id, Contract.name, Contract.provider, Contract.reference)
        .filter(Contract.merged_into_id == contract.id, Contract.status == MERGED)
        .order_by(Contract.id)
        .all()
    )
    cancellation = (
        db.query(LetterDraft.filed_file_id, LetterDraft.filed_at)
        .join(FileRecord, FileRecord.id == LetterDraft.filed_file_id)
        .filter(LetterDraft.contract_id == contract.id, LetterDraft.kind == "cancellation")
        .order_by(LetterDraft.filed_at.desc())
        .first()
    )
    return {
        "id": contract.id,
        "provider": contract.provider,
        "name": contract.name,
        "category": contract.category,
        "holder": contract.holder,
        "project_id": contract.project_id,
        "reason": contract.reason,
        "ended_on": contract.ended_on.isoformat() if contract.ended_on else None,
        "cancelled_on": contract.cancelled_on.isoformat() if contract.cancelled_on else None,
        "kind": contract.kind,
        "reference": contract.reference,
        "price_cents": contract.price_cents,
        "currency": contract.currency,
        "period": contract.period,
        "payment_kind": contract.payment_kind,
        "monthly_cents": round(monthly) if monthly is not None else None,
        "start_date": contract.start_date.isoformat() if contract.start_date else None,
        "renews_on": contract.renews_on.isoformat() if contract.renews_on else None,
        "cancel_by": contract.cancel_by.isoformat() if contract.cancel_by else None,
        "withdraw_until": contract.withdraw_until.isoformat() if contract.withdraw_until else None,
        "term_months": contract.term_months,
        "notice_count": contract.notice_count,
        "notice_unit": contract.notice_unit,
        "renewal_months": contract.renewal_months,
        "status": contract.status,
        "merged": [{"id": i, "name": n or p, "provider": p, "reference": r} for i, n, p, r in merged],
        "one_off": contract.status == "suggested" and is_one_off(contract.kind),
        "documents": [
            {"id": fid, "title": title or name or f"#{fid}", "created_at": created.isoformat() if created else None}
            for fid, title, name, created in links
        ],
        "latest_document_id": links[0][0] if links else None,
        "cancellation": {"file_id": cancellation[0], "written_on": cancellation[1].date().isoformat()}
        if cancellation
        else None,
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
