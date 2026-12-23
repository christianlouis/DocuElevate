"""What each Tribe uses and what it costs the operator (#1506).

The pipeline adds to ``tribe_usage_daily`` at the moment something happens:

* :func:`book_document` once per document. ``FileRecord.usage_booked_at`` marks it, so reprocessing or a repeated
  task never counts a document twice.
* :func:`book_ai_call` for every answer of an AI provider, with the token counts the provider reports. A repeated
  call costs again, so it counts again.
* :func:`book_ocr` for every document an OCR engine has read, with its pages.

Costs are estimates from the price tables ``USAGE_AI_PRICES`` and ``USAGE_OCR_PRICES``. Something without a price is
counted as *unknown*, never as free. A call with an account's or a Tribe's own provider account costs the operator
nothing. Local engines cost nothing per call either.

Only numbers are stored, no titles, texts or file ids. Booking never disturbs the work it counts: a failure is logged
and forgotten.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.config import settings
from app.models import QUARANTINE_TRIBE_ID, FileRecord, Tribe, TribeMembership, TribeSubscription, TribeUsageDaily
from app.utils.ai_training import _ai_file
from app.utils.fact_reminders import instance_now

logger = logging.getLogger(__name__)

DOCUMENTS = "documents"
_AI = "ai:"
_OCR = "ocr:"
_COUNTERS = ("documents", "pages", "calls", "input_tokens", "output_tokens", "cost_cents", "unpriced")


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


def _price_table(raw: str | None, name: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        table = json.loads(raw)
    except ValueError:
        table = None
    if not isinstance(table, dict):
        logger.warning("%s is not a valid JSON object; costs are counted as unknown", name)
        return {}
    return table


def _price(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def ai_cost_cents(model: str, input_tokens: int | None, output_tokens: int | None) -> float | None:
    """Return the estimated cost of a call in EUR cents, or ``None`` when the price or the tokens are unknown."""
    entry = _price_table(settings.usage_ai_prices, "USAGE_AI_PRICES").get(model)
    if not isinstance(entry, dict) or input_tokens is None or output_tokens is None:
        return None
    per_input, per_output = _price(entry.get("input")), _price(entry.get("output"))
    if per_input is None or per_output is None:
        return None
    return (input_tokens * per_input + output_tokens * per_output) / 1_000_000 * 100


def ocr_cost_cents(provider: str, pages: int) -> float | None:
    """Return the estimated cost of reading *pages* in EUR cents, or ``None`` when it is unknown."""
    from app.utils.ai_consent import CLOUD_OCR_PROVIDERS

    if provider not in CLOUD_OCR_PROVIDERS:
        return 0.0
    per_thousand = _price(_price_table(settings.usage_ocr_prices, "USAGE_OCR_PRICES").get(provider))
    return None if per_thousand is None or not pages else pages * per_thousand / 1000 * 100


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------


def _account(db: Session, file_id: int | None, owner_id: str | None) -> tuple[str, str]:
    """Return ``(tribe_id, owner_id)`` to book on; the owner is only named when there is no Tribe."""
    from app.utils.tribe_scope import personal_tribe_id
    from app.utils.tribe_subscriptions import billing_tribe_id

    if file_id is not None:
        row = (
            db.query(FileRecord.billing_tribe_id, FileRecord.tribe_id, FileRecord.owner_id)
            .filter(FileRecord.id == file_id)
            .first()
        )
        if row is not None:
            tribe_id = row[0] or (row[1] if row[1] != QUARANTINE_TRIBE_ID else None)
            if tribe_id:
                return str(tribe_id), ""
            owner_id = row[2] or owner_id
    if not owner_id:
        return "", ""
    tribe_id = billing_tribe_id(db, owner_id)
    if tribe_id is None:
        # Work without a document, such as a question in the chat: the own Tribe, else the only one there is.
        tribes = [str(row[0]) for row in db.query(TribeMembership.tribe_id).filter_by(user_id=owner_id)]
        personal = personal_tribe_id(owner_id)
        tribe_id = personal if personal in tribes else (tribes[0] if len(tribes) == 1 else None)
    return (str(tribe_id), "") if tribe_id else ("", owner_id)


def _add(db: Session, account: tuple[str, str], service: str, *, own_key: bool = False, **numbers: float) -> None:
    """Add *numbers* to today's row in one statement, so parallel workers never lose a count. The caller commits."""
    key = {
        "day": instance_now().date(),
        "tribe_id": account[0],
        "owner_id": account[1],
        "service": service[:160],
        "own_key": own_key,
    }
    values = {name: numbers.get(name, 0) for name in _COUNTERS}
    insert: Any = postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert
    statement = insert(TribeUsageDaily).values(**key, **values)
    db.execute(
        statement.on_conflict_do_update(
            index_elements=list(key),
            set_={name: getattr(TribeUsageDaily, name) + statement.excluded[name] for name in _COUNTERS},
        )
    )


def _book(what: str, write: Any) -> None:
    from app.database import SessionLocal

    try:
        with SessionLocal() as db:
            write(db)
            db.commit()
    except Exception as exc:  # noqa: BLE001 - counting must never stop the work it counts
        logger.warning("Could not book the usage of %s: %s", what, type(exc).__name__)


def book_document(file_id: int, pages: int) -> None:
    """Count a document and its pages, once in its life. The parts of a split scan bring no new pages."""

    def write(db: Session) -> None:
        marked = db.execute(
            update(FileRecord)
            .where(FileRecord.id == file_id, FileRecord.usage_booked_at.is_(None))
            .values(usage_booked_at=dt.datetime.now(dt.timezone.utc))
            .execution_options(synchronize_session=False)
        )
        if marked.rowcount != 1:  # type: ignore[attr-defined]
            return
        part = db.query(FileRecord.split_parent_id).filter(FileRecord.id == file_id).scalar() is not None
        _add(db, _account(db, file_id, None), DOCUMENTS, documents=1, pages=0 if part else pages)

    _book("a document", write)


def _tokens(usage: Any, *names: str) -> int | None:
    for name in names:
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if type(value) is int and value >= 0:
            return value
    return None


def book_ai_call(model: str, usage: Any, *, own_key: bool = False, local: bool = False) -> None:
    """Count one answer of an AI provider for the document or account the current work belongs to.

    Args:
        model: The model as it was requested. This is the name to use in ``USAGE_AI_PRICES``.
        usage: The usage object of the response (OpenAI names, or Ollama's counters as a dict).
        own_key: The call was paid by an account's or a Tribe's own provider account.
        local: The model runs on the operator's own hardware.
    """
    from app.utils.ai_consent import current_ai_owner

    input_tokens = _tokens(usage, "prompt_tokens", "prompt_eval_count")
    output_tokens = _tokens(usage, "completion_tokens", "eval_count")
    if output_tokens is None and _tokens(usage, "total_tokens") == input_tokens:
        output_tokens = 0  # embeddings report no output
    cost = 0.0 if own_key or local else ai_cost_cents(model, input_tokens, output_tokens)
    file_id, owner_id = _ai_file.get(), current_ai_owner()
    _book(
        "an AI call",
        lambda db: _add(
            db,
            _account(db, file_id, owner_id),
            _AI + model,
            own_key=own_key,
            calls=1,
            input_tokens=input_tokens or 0,
            output_tokens=output_tokens or 0,
            cost_cents=cost or 0.0,
            unpriced=int(cost is None),
        ),
    )


def count_pages(path: str) -> int:
    """Return the pages of a PDF (1 for a picture), or 0 when it cannot be read."""
    if os.path.splitext(path)[1].lower() != ".pdf":
        return 1
    try:
        from app.utils.pdf_security import open_pdf_reader

        with open(path, "rb") as handle:
            return len(open_pdf_reader(handle).pages)
    except Exception:  # noqa: BLE001 - an unreadable file is reported by the pipeline
        return 0


def book_ocr(provider: str, path: str, *, own_key: bool = False, file_id: int | None = None) -> None:
    """Count the pages an OCR engine has read."""
    from app.utils.ai_consent import current_ai_owner

    pages = count_pages(path)
    cost = 0.0 if own_key else ocr_cost_cents(provider, pages)
    owner_id = current_ai_owner()
    _book(
        "an OCR run",
        lambda db: _add(
            db,
            _account(db, file_id, owner_id),
            _OCR + provider,
            own_key=own_key,
            calls=1,
            pages=pages,
            cost_cents=cost or 0.0,
            unpriced=int(cost is None),
        ),
    )


# ---------------------------------------------------------------------------
# Reading (never touches ``files``)
# ---------------------------------------------------------------------------


def month_of(day: dt.date, back: int = 0) -> tuple[dt.date, dt.date]:
    """Return the first day of the month *back* months before *day*, and the first day of the month after it."""
    index = day.year * 12 + day.month - 1 - back
    return dt.date(index // 12, index % 12 + 1, 1), dt.date((index + 1) // 12, (index + 1) % 12 + 1, 1)


def documents_this_month(db: Session, tribe_id: str) -> int:
    """Return how many documents a Tribe brought in this month."""
    start, end = month_of(instance_now().date())
    total = (
        db.query(func.sum(TribeUsageDaily.documents))
        .filter(TribeUsageDaily.tribe_id == tribe_id, TribeUsageDaily.day >= start, TribeUsageDaily.day < end)
        .scalar()
    )
    return int(total or 0)


@dataclass
class UsageRow:
    """One Tribe (or one owner without a Tribe) in one month."""

    name: str
    kind: str
    documents: int = 0
    pages: int = 0
    ocr_pages: dict[str, int] = field(default_factory=dict)
    ai_calls: int = 0
    own_ai_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    unpriced: int = 0
    revenue: float = 0.0
    limit: int = 0

    @property
    def margin(self) -> float:
        """Return what is left of the plan price. Too high while there are calls without a known price."""
        return self.revenue - self.cost

    @property
    def above_limit(self) -> bool:
        """Return whether the documents of this month alone are above the fair-use number of the plan."""
        return bool(self.limit) and self.documents > self.limit


SORT_KEYS = ("name", "documents", "pages", "ai_calls", "cost", "revenue", "margin")


def _net_revenue(subscription: TribeSubscription, tier: dict[str, Any], end: dt.date) -> float:
    """Return what the plan brings in per month without VAT; nothing in a trial, after the end, or free of charge."""
    if subscription.free_of_charge or subscription.status != "active":
        return 0.0
    if subscription.period_start is not None and subscription.period_start.date() >= end:
        return 0.0
    yearly = subscription.billing_cycle == "yearly"
    gross = float(tier["price_yearly"]) / 12 if yearly else float(tier["price_monthly"])
    return gross / (1 + settings.usage_vat_percent / 100)


def monthly_overview(db: Session, back: int = 0, sort: str = "cost", descending: bool = True) -> list[UsageRow]:
    """Return usage, estimated cost and revenue per Tribe for this month (``back=0``) or an earlier one."""
    from app.utils.subscription import get_tier

    start, end = month_of(instance_now().date(), back)
    subscriptions = {str(row.tribe_id): row for row in db.query(TribeSubscription)}
    names = {str(tribe_id): str(name) for tribe_id, name in db.query(Tribe.id, Tribe.name)}
    rows: dict[tuple[str, str], UsageRow] = {}

    def row_for(tribe_id: str, owner_id: str) -> UsageRow:
        key = (tribe_id, owner_id)
        if key not in rows:
            if tribe_id:
                rows[key] = UsageRow(names.get(tribe_id, ""), "tribe" if tribe_id in names else "deleted")
            else:
                rows[key] = UsageRow(owner_id, "owner" if owner_id else "none")
        return rows[key]

    for tribe_id, subscription in subscriptions.items():
        row, tier = row_for(tribe_id, ""), get_tier(str(subscription.plan_id), db)
        row.limit = int(tier.get("monthly_upload_limit") or 0)
        row.revenue = _net_revenue(subscription, tier, end)

    totals = (
        db.query(
            TribeUsageDaily.tribe_id,
            TribeUsageDaily.owner_id,
            TribeUsageDaily.service,
            TribeUsageDaily.own_key,
            *(func.sum(getattr(TribeUsageDaily, name)) for name in _COUNTERS),
        )
        .filter(TribeUsageDaily.day >= start, TribeUsageDaily.day < end)
        .group_by(TribeUsageDaily.tribe_id, TribeUsageDaily.owner_id, TribeUsageDaily.service, TribeUsageDaily.own_key)
    )
    for tribe_id, owner_id, service, own_key, documents, pages, calls, tokens_in, tokens_out, cents, unpriced in totals:
        row = row_for(tribe_id, owner_id)
        row.documents += int(documents)
        row.cost += float(cents) / 100
        row.unpriced += int(unpriced)
        if service == DOCUMENTS:
            row.pages += int(pages)
        elif service.startswith(_OCR):
            engine = service.removeprefix(_OCR)
            row.ocr_pages[engine] = row.ocr_pages.get(engine, 0) + int(pages)
        else:
            row.ai_calls += int(calls)
            row.own_ai_calls += int(calls) if own_key else 0
            row.input_tokens += int(tokens_in)
            row.output_tokens += int(tokens_out)

    column = sort if sort in SORT_KEYS else "cost"

    def order(row: UsageRow) -> Any:
        value = getattr(row, column)
        return value.casefold() if isinstance(value, str) else value

    return sorted(rows.values(), key=order, reverse=descending)
