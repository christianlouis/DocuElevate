"""Keep the dates of a contract up to date (#2139): until when to cancel, and until when to withdraw.

The day to cancel by comes from the terms a person entered, see :mod:`app.utils.contract_terms`. When it passes and the
contract renews, the next one takes its place.
"""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import Contract, ContractDocument, DocumentFact, OwnDate
from app.services import own_dates
from app.utils.contract_terms import Result, Terms, compute
from app.utils.upcoming import invalidate_upcoming_counts

logger = logging.getLogger(__name__)


def terms_of(contract: Contract) -> Terms:
    """Return what is stored about the end of a contract."""
    return Terms(
        contract.start_date, contract.term_months, contract.notice_count, contract.notice_unit, contract.renewal_months
    )


def _in_a_letter(db: Session, contract: Contract, day: dt.date) -> bool:
    """Return whether one of the contract's letters names the same day to cancel by, which then stands for it."""
    found = (
        db.query(DocumentFact.id)
        .join(ContractDocument, ContractDocument.file_id == DocumentFact.file_id)
        .filter(ContractDocument.contract_id == contract.id)
        .filter(DocumentFact.kind == "cancel_by", DocumentFact.due_date == day)
    )
    return found.first() is not None


def sync(db: Session, contract: Contract, today: dt.date | None = None) -> Result | None:
    """Compute the dates of *contract* anew and show them under "What is coming up". The caller commits."""
    today = today or dt.date.today()
    db.flush()  # a date that was just put on a letter counts below
    result = None
    if contract.notice_count is not None:
        result = compute(terms_of(contract), today)
        contract.cancel_by = result.cancel_by if result else None
        contract.renews_on = (
            result.ends_on + dt.timedelta(days=1) if result and result.ends_on and contract.renewal_months else None
        )
    owner_id = own_dates.account(contract.owner_id)
    runs = contract.status == "active" and contract.cancelled_on is None and contract.ended_on is None
    name = str(contract.name or contract.provider)
    for kind, day in ((own_dates.CONTRACT, contract.cancel_by), (own_dates.WITHDRAW, contract.withdraw_until)):
        ref = f"{kind}:{contract.id}"
        shown = runs and day is not None and day >= today
        if shown and kind == own_dates.CONTRACT and _in_a_letter(db, contract, day):
            shown = False
        if shown:
            own_dates.put(db, owner_id, kind, ref, day, name, reopen=True)
        else:
            own_dates.drop(db, owner_id, ref)
    invalidate_upcoming_counts(contract.owner_id)
    return result


def refresh_all(db: Session, today: dt.date | None = None) -> int:
    """Move every date on that passed, and drop those of contracts that ended meanwhile. Safe to repeat."""
    kinds = (own_dates.CONTRACT, own_dates.WITHDRAW)
    dated = {int(str(ref).rpartition(":")[2]) for (ref,) in db.query(OwnDate.ref).filter(OwnDate.kind.in_(kinds))}
    ids = [
        contract_id
        for (contract_id,) in db.query(Contract.id).filter(
            or_(Contract.id.in_(dated), Contract.notice_count.isnot(None))
        )
    ]
    for contract_id in ids:
        contract = db.get(Contract, contract_id)
        if contract is not None:
            sync(db, contract, today)
    db.commit()
    return len(ids)
