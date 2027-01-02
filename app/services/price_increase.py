"""What a letter about a new price means (#2151): old and new price, the difference in a year, and the way out.

The last day to react is the one the letter names. When it names none, the page says so and explains the rule of the law
without working out a day: when a letter arrived is not known for sure.

Sources, read on 2027-01-01:

* Electricity and gas: leave without notice on the day the change takes effect (§ 41 (5) EnWG).
* Telephone and internet: three months from the notice, at the earliest on the day of the change (§ 57 (1) TKG).
* Insurance: one month from the notice when the price rises and the cover does not (§ 40 (1) VVG).
* Rent: agree or not until the end of the second month after the letter (§ 558b (2) BGB), and until the same day a
  right to leave early (§ 561 (1) BGB).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.models import Contract, ContractPrice, DocumentFact, FileRecord
from app.services.reply_drafts import contract_of
from app.utils.contracts import PERIOD_MONTHS

_LAW = "https://www.gesetze-im-internet.de/"
#: By the category of a contract: the texts ``price_change.law_<key>`` and where the rule stands.
LAWS = {
    "energy": _LAW + "enwg_2005/__41.html",
    "telecom": _LAW + "tkg_2021/__57.html",
    "insurance": _LAW + "vvg_2008/__40.html",
    "home": _LAW + "bgb/__558b.html",
}
#: A larger step is rather another period, such as a price per year instead of per month.
MAX_FACTOR = 3


@dataclass(frozen=True)
class PriceIncrease:
    """A new price from a letter. ``old_cents`` is missing when nobody knows what it was before."""

    fact: DocumentFact
    contract: Contract | None
    new_cents: int
    currency: str
    old_cents: int | None
    period: str | None
    last_day: dt.date | None
    last_day_quote: str

    @property
    def year_cents(self) -> int | None:
        """What changes in a whole year; less is negative."""
        if self.old_cents is None or self.period not in PERIOD_MONTHS:
            return None
        return (self.new_cents - self.old_cents) * 12 // PERIOD_MONTHS[self.period]

    @property
    def rises(self) -> bool:
        """Whether it is known to become more expensive."""
        return self.old_cents is not None and self.new_cents > self.old_cents

    @property
    def category(self) -> str:
        """Return the kind of contract that has a rule of its own, or an empty string."""
        key = str(self.contract.category or "") if self.contract else ""
        return key if key in LAWS else ""


def _old_price(db: Session, contract: Contract, record: FileRecord, new: int, currency: str) -> int | None:
    """Return the price before this letter: what was replaced by it, else what the contract still says."""
    earlier = db.query(ContractPrice).filter(ContractPrice.contract_id == contract.id, ContractPrice.price_cents != new)
    if contract.price_cents != new:  # once the contract has the new price, the last one before it is the old one
        earlier = earlier.filter(ContractPrice.file_id == record.id)
    replaced = earlier.filter(ContractPrice.period == contract.period).order_by(ContractPrice.id.desc()).first()
    source: Any = replaced or contract
    old = source.price_cents
    if old is None or old == new or (source.currency or "EUR") != currency or old > new * MAX_FACTOR:
        return None
    return int(old) if new <= old * MAX_FACTOR else None


def of_letter(db: Session, record: FileRecord) -> PriceIncrease | None:
    """Return the new price a letter announces, or ``None``. A letter with several prices gets no explanation."""
    facts = db.query(DocumentFact).filter(DocumentFact.file_id == record.id, DocumentFact.status != "dismissed").all()
    prices = [one for one in facts if one.kind == "price_change" and (one.amount_cents or 0) > 0]
    if not prices or len({(one.amount_cents, one.currency) for one in prices}) > 1:
        return None
    fact = prices[0]
    new, currency = int(fact.amount_cents), str(fact.currency or "EUR")
    contract = contract_of(db, record)
    days = [one for one in facts if one.kind in ("cancel_by", "deadline") and one.due_date]
    last = min(days, key=lambda one: one.due_date, default=None)
    return PriceIncrease(
        fact=fact,
        contract=contract,
        new_cents=new,
        currency=currency,
        old_cents=_old_price(db, contract, record, new, currency) if contract is not None else None,
        period=str(contract.period) if contract is not None and contract.period else None,
        last_day=last.due_date if last is not None else None,
        last_day_quote=str(last.evidence or "") if last is not None else "",
    )
