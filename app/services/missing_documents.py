"""Everything that is missing, in one list (#1948), and fetching it from a customer portal (#1951).

Five places know what did not arrive: regular mail, the bank accounts, the tax folder, the year file of a property and
the payments. :func:`collect` reads them all and returns the same shape for each. What a person says about an entry goes
back to the place it came from. Only the hints of the tax folder have no place for it, and a fetched file that is still
being processed; both are kept in ``missing_document_notes``.

Every entry has a key: ``mail:<hint>:<day>``, ``statement:<account>:<month>``, ``tax:<year>:<kind>:<name hash>``,
``property:<code>:<year>:<document>`` or ``payment:<line>``. It names a period, so an answer never covers the next one.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any
from uuid import NAMESPACE_OID, uuid5

from sqlalchemy import func, or_
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import (
    FileRecord,
    FinancialAccount,
    FinancialAccountMonth,
    MissingDocumentNote,
    RegularMailHint,
    SenderPortal,
    TaxItem,
)
from app.services import payment_matching as payments
from app.services import regular_mail
from app.utils import property_year, receipt_session
from app.utils.cache import cache_get, cache_set
from app.utils.contracts import provider_key
from app.utils.fact_reminders import instance_now
from app.utils.financial_accounts import missing_months, statement_source, web_address
from app.utils.i18n import translate
from app.utils.tax_folder import HOUSEHOLD, hints_for, person_key, visible_rows

logger = logging.getLogger(__name__)

MAIL, STATEMENT, TAX, PROPERTY, PAYMENT = SOURCES = ("mail", "statement", "tax", "property", "payment")
NOT_NEEDED, THERE, OPEN, UPLOADED = "not_needed", "there", "open", "uploaded"
ANSWERS = (NOT_NEEDED, THERE, OPEN)

#: A statement comes some days after its month.
STATEMENT_DAYS = 10
#: Papers for the tax return of a year come until the end of February.
TAX_MONTH = 3
#: A service charge statement may take the whole next year, so it is missed one year later than the rest.
SLOW_AREAS = frozenset({"service_charges"})
#: A fetched file that is not there after this long got lost on the way, and its entry is missing again.
UPLOAD_DAYS = 2
#: The nightly check counts anew; the number lives a little longer than a day.
COUNT_SECONDS = 30 * 3600


@dataclass(frozen=True)
class Entry:
    """One missing document: what it is, since when, and where to get it."""

    key: str
    source: str
    title: str
    #: Who sends it; empty when nobody in particular does.
    sender: str
    #: The month, the year or the day it is about: ``2026-11``, ``2026`` or ``2026-11-30``.
    period: str
    #: The day from which it is missing.
    since: dt.date
    #: The page where a person downloads it, and what to click there.
    url: str = ""
    hint: str = ""
    #: The page of DocuElevate that says more.
    page: str = ""
    #: Whether a fetched file is on its way.
    uploaded: bool = False
    #: Entries of one group are shown together: the months of one account.
    group: str = ""

    def as_dict(self) -> dict[str, Any]:
        """Return the entry as the API shows it."""
        return {**asdict(self), "since": self.since.isoformat()}


def account_of(owner_id: str | None) -> str:
    """Return the owner id under which notes are stored; an instance without sign-in has one account."""
    return owner_id or "default"


def _own_files(db: Session, owner_id: str | None) -> Query:
    """The person's own documents, for the nightly check that has no request."""
    files = db.query(FileRecord).filter(FileRecord.deleted_at.is_(None))
    return files.filter(FileRecord.owner_id == owner_id) if settings.multi_user_enabled else files


# --------------------------------------------------------------------------- notes


def _note(db: Session, owner: str, key: str) -> MissingDocumentNote:
    """The stored note about an entry; a new one is added to the session."""
    found = (
        db.query(MissingDocumentNote)
        .filter(MissingDocumentNote.owner_id == owner, MissingDocumentNote.entry == key)
        .first()
    )
    if found is None:
        found = MissingDocumentNote(owner_id=owner, entry=key)
        db.add(found)
    return found


def _notes(db: Session, owner: str) -> dict[str, str]:
    """Return the state of every noted entry, without uploads that got lost."""
    lost = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=UPLOAD_DAYS)
    rows = db.query(MissingDocumentNote.entry, MissingDocumentNote.state).filter(
        MissingDocumentNote.owner_id == owner,
        or_(MissingDocumentNote.state != UPLOADED, MissingDocumentNote.updated_at >= lost),
    )
    return {str(entry): str(state) for entry, state in rows}


# --------------------------------------------------------------------------- the five sources


def missing_statement_months(db: Session, account: FinancialAccount, today: dt.date | None = None) -> dict[str, bool]:
    """Return the months of an account without a statement, and whether a file for it is being processed.

    Months for which the person needs no statement are left out.
    """
    gaps = missing_months(list(receipt_session.filed_months(db, account)), str(account.rhythm), today)
    if not gaps:
        return {}
    notes = {
        str(note.month): note
        for note in db.query(FinancialAccountMonth).filter(
            FinancialAccountMonth.account_id == account.id, FinancialAccountMonth.month.in_(gaps)
        )
    }
    return {
        month: bool(month in notes and notes[month].upload_hash)
        for month in gaps
        if month not in notes or not notes[month].not_needed
    }


def _month_after(month: str) -> dt.date:
    return receipt_session.month_bounds(month)[1].date()


def _statements(db: Session, owner: str, locale: str, today: dt.date) -> list[Entry]:
    accounts = (
        db.query(FinancialAccount)
        .filter(FinancialAccount.owner_id == owner, FinancialAccount.status == "confirmed")
        .order_by(FinancialAccount.institution, FinancialAccount.id)
    )
    entries = []
    for account in accounts:
        name = payments.account_name(account)
        source = statement_source(account)
        hint = source["hint"] or (
            translate(f"statement_hint.{source['hint_key']}", locale) if source["hint_key"] else ""
        )
        found = missing_statement_months(db, account, today - dt.timedelta(days=STATEMENT_DAYS))
        entries += [
            Entry(
                key=f"{STATEMENT}:{account.id}:{month}",
                source=STATEMENT,
                title=name,
                sender=str(account.institution or ""),
                period=month,
                since=_month_after(month),
                url=source["url"] or "",
                hint=hint,
                page=f"/receipts/{month}",
                uploaded=uploaded,
                group=f"{STATEMENT}:{account.id}",
            )
            for month, uploaded in reversed(found.items())
        ]
    return entries


def _mail(db: Session, owner_id: str | None) -> list[Entry]:
    return [
        Entry(
            key=f"{MAIL}:{hint.id}:{hint.expected_on.isoformat()}",
            source=MAIL,
            title=str(hint.title or hint.sender),
            sender=str(hint.sender),
            period=hint.expected_on.isoformat(),
            since=hint.expected_on,
            page=f"/files/{hint.file_id}",
        )
        for hint in regular_mail.page_hints(db, owner_id)["open"]
    ]


def _name_key(name: str) -> str:
    """Return a short, stable id for a name, so that keys stay short. It protects nothing."""
    return uuid5(NAMESPACE_OID, name.casefold()).hex[:12]


def _tax_key(year: int, person: str, kind: str, name: str = "") -> str:
    return f"{TAX}:{year}:{kind}:{_name_key(f'{person}|{name}')}"


def tax_hints(db: Session, owner: str, rows: list[Any], year: int, person: str) -> list[dict[str, Any]]:
    """Return the hints of the tax folder without those this person has answered."""
    done = {entry for entry, state in _notes(db, owner).items() if state in (NOT_NEEDED, THERE)}
    hints = []
    for hint in hints_for(rows, year, person):
        names = [name for name in hint["names"] if _tax_key(year, person, hint["kind"], name) not in done]
        if names or (not hint["names"] and _tax_key(year, person, hint["kind"]) not in done):
            hints.append({**hint, "names": names})
    return hints


def _tax(db: Session, owner_id: str | None, locale: str, today: dt.date, request: Any) -> list[Entry]:
    owner = account_of(owner_id)
    year = today.year - (1 if today.month >= TAX_MONTH else 2)
    rows = visible_rows(db, owner, request, years=(year, year - 1))
    if settings.multi_user_enabled:  # letters that others share are theirs to find
        rows = [(item, record) for item, record in rows if record.owner_id == owner_id]
    entries: dict[str, Entry] = {}
    for person in dict.fromkeys((person_key(owner), HOUSEHOLD)):
        for hint in tax_hints(db, owner, rows, year, person):
            title = translate(f"missing.tax_{hint['kind']}", locale)
            for name in hint["names"] or [""]:
                key = _tax_key(year, person, hint["kind"], name)
                entries[key] = Entry(
                    key=key,
                    source=TAX,
                    title=title,
                    sender=name,
                    period=str(year),
                    since=dt.date(year + 1, TAX_MONTH, 1),
                    page=f"/tax/{year}",
                )
    return list(entries.values())


def _properties(db: Session, owner_id: str | None, files: Query, locale: str, today: dt.date) -> list[Entry]:
    owner = account_of(owner_id)
    found = property_year.properties_of(db, owner)
    if not found:
        return []
    rental = db.query(TaxItem.file_id).filter(TaxItem.purpose == "rental", TaxItem.project_label.isnot(None))
    # Only documents that can belong to a property; an archive has tens of thousands of others.
    files = files.filter(
        or_(FileRecord.ai_metadata.like('%"sphere"%"property"%'), FileRecord.id.in_(rental.distinct()))
    )
    entries = []
    for prop in found:
        slow = {
            item["key"]
            for item in property_year.expected_for(db, owner, prop["code"])
            if item["area"] in SLOW_AREAS and item["kind"] == "year"
        }
        for year, late in ((today.year - 1, False), (today.year - 2, True)):
            if not late and today.month < TAX_MONTH:
                continue
            report = property_year.build_report(db, files, owner, prop, year, locale)
            if not report.documents:  # nothing of this year was filed here at all
                continue
            entries += [
                Entry(
                    key=f"{PROPERTY}:{prop['code']}:{year}:{item['key']}",
                    source=PROPERTY,
                    title=f"{item['label']}, {prop['name']}",
                    sender="",
                    period=str(year),
                    since=dt.date(year + (2 if late else 1), 1 if late else TAX_MONTH, 1),
                    page=f"/properties/{prop['code']}/{year}",
                )
                for item in report.missing
                if (item["key"] in slow) == late
            ]
    return entries


def _payments(db: Session, owner_id: str | None, today: dt.date) -> list[Entry]:
    if not owner_id:
        return []
    entries = []
    for year in (today.year, today.year - 1):
        entries += [
            Entry(
                key=f"{PAYMENT}:{row['line_id']}",
                source=PAYMENT,
                title=str(row["counterparty"] or row["account"]),
                sender=str(row["counterparty"] or ""),
                period=row["date"],
                since=dt.date.fromisoformat(row["date"]),
                page=f"/payments/{year}",
            )
            for row in payments.overview(db, owner_id, year)["missing"]
        ]
    return entries


# --------------------------------------------------------------------------- the list


def _without_doubles(entries: list[Entry]) -> list[Entry]:
    """Leave out a hint of the tax folder when regular mail misses the same letter already."""
    kinds = {(one.title.casefold(), provider_key(one.sender)) for one in entries if one.source == MAIL}
    senders = {sender for _, sender in kinds}
    wage = any("lohnsteuer" in title or "wage tax" in title for title, _ in kinds)
    return [
        one for one in entries if one.source != TAX or not (provider_key(one.sender) in senders if one.sender else wage)
    ]


def collect(
    db: Session,
    owner_id: str | None,
    files: Query,
    locale: str,
    *,
    request: Any = None,
    today: dt.date | None = None,
    with_payments: bool = True,
) -> list[Entry]:
    """Return everything that is missing for one person, source by source.

    Args:
        db: The session.
        owner_id: The person; ``None`` on an instance without sign-in.
        files: The person's own documents, a scoped ``FileRecord`` query.
        locale: The language of the titles.
        request: The current request, which limits the tax entries as their page does.
        today: The day to look from.
        with_payments: Whether payments without a receipt belong to the answer.
    """
    today = today or instance_now().date()
    owner = account_of(owner_id)
    entries = [
        *_mail(db, owner_id),
        *_statements(db, owner, locale, today),
        *_tax(db, owner_id, locale, today, request),
        *_properties(db, owner_id, files, locale, today),
        *(_payments(db, owner_id, today) if with_payments else []),
    ]
    notes = _notes(db, owner)
    portals = {
        str(row.sender_key): str(row.url) for row in db.query(SenderPortal).filter(SenderPortal.owner_id == owner)
    }
    return [
        Entry(
            **{
                **asdict(one),
                "url": one.url or portals.get(provider_key(one.sender), "") if one.sender else one.url,
                "uploaded": one.uploaded or notes.get(one.key) == UPLOADED,
            }
        )
        for one in _without_doubles(entries)
    ]


def _count_key(owner_id: str | None) -> str:
    return f"missing_documents:{account_of(owner_id)}"


def remember_count(owner_id: str | None, entries: Iterable[Entry]) -> int:
    """Keep the number for the start page, which never works it out itself: that takes too long there."""
    count = len({one.group or one.key for one in entries if not one.uploaded})
    cache_set(_count_key(owner_id), count, ttl=COUNT_SECONDS)
    return count


def known_count(owner_id: str | None) -> int:
    """Return how many documents were missing when somebody looked last; 0 when nobody did."""
    return int(cache_get(_count_key(owner_id)) or 0)


def count_everyone(db: Session) -> int:
    """Count what is missing for every person, for the start page. Returns for how many people it worked."""
    done = 0
    owners = {row[0] for row in db.query(FileRecord.owner_id).filter(FileRecord.deleted_at.is_(None)).distinct()}
    for owner_id in sorted(owners, key=lambda one: one or ""):
        try:
            remember_count(owner_id, collect(db, owner_id, _own_files(db, owner_id), "en"))
            done += 1
        except Exception as exc:  # noqa: BLE001 - one person must not stop the others
            db.rollback()
            logger.warning("Could not count missing documents of one person: %s", type(exc).__name__)
        db.expire_all()
    return done


# --------------------------------------------------------------------------- answers


def _parts(key: str) -> list[str]:
    """Split a key. Raises ``LookupError`` when it is none."""
    source, *rest = key.split(":")
    if len(rest) != {MAIL: 2, STATEMENT: 2, TAX: 3, PROPERTY: 3, PAYMENT: 1}.get(source, -1) or not all(rest):
        raise LookupError("Unknown entry")
    return [source, *rest]


def _number(text: str) -> int:
    if not text.isdecimal() or len(text) > 9:
        raise LookupError("Unknown entry")
    return int(text)


def _hint(db: Session, owner_id: str | None, number: str, day: str) -> RegularMailHint:
    hint = regular_mail.hints_of(db, owner_id).filter(RegularMailHint.id == _number(number)).first()
    if hint is None or hint.expected_on.isoformat() != day:
        raise LookupError("Unknown entry")
    return hint


def _account(db: Session, owner: str, number: str) -> FinancialAccount:
    account = (
        db.query(FinancialAccount)
        .filter(FinancialAccount.id == _number(number), FinancialAccount.owner_id == owner)
        .first()
    )
    if account is None:
        raise LookupError("Unknown entry")
    return account


def _check_tax(rest: list[str]) -> None:
    year, kind, name = rest
    if not 1990 <= _number(year) <= 2100 or kind not in ("wage_statement", "donations") or len(name) != 12:
        raise LookupError("Unknown entry")


def answer(db: Session, owner_id: str | None, key: str, said: str) -> None:
    """Store that a document is not needed or already there, where its source keeps that, or take it back.

    Does not commit, except for the year file of a property.

    Raises:
        LookupError: The entry is not one of this person's.
        ValueError: The answer does not fit the entry.
    """
    if said not in ANSWERS:
        raise ValueError("Unknown answer")
    source, *rest = _parts(key)
    owner, settled = account_of(owner_id), said != OPEN
    if source == MAIL:
        regular_mail.answer(_hint(db, owner_id, *rest), "skip" if settled else "undo", instance_now().date())
    elif source == STATEMENT:
        if not receipt_session.valid_month(rest[1]):
            raise LookupError("Unknown entry")
        receipt_session.month_note(db, _account(db, owner, rest[0]), rest[1]).not_needed = settled
    elif source == PAYMENT:
        line = payments.owned_line(db, owner, _number(rest[0]))
        if line is None:
            raise LookupError("Unknown entry")
        if said == THERE:
            raise ValueError("Choose the receipt on the page of the payments")
        line.no_receipt_needed = settled
    elif source == PROPERTY:
        code, year, item = rest
        if property_year.property_by_code(db, owner, code) is None:
            raise LookupError("Unknown entry")
        marked = [one for one in property_year.not_applicable_for(db, owner, code, _number(year)) if one != item]
        known = {one["key"] for one in property_year.expected_for(db, owner, code)}
        if item not in known:
            raise LookupError("Unknown entry")
        kept = [one for one in marked if one in known]
        property_year.save_not_applicable(db, owner, code, _number(year), [*kept, item] if settled else kept)
    else:
        _check_tax(rest)
        note = _note(db, owner, key)
        note.state, note.upload_hash = said, None
    db.flush()


# --------------------------------------------------------------------------- fetching


def set_portal(db: Session, owner_id: str | None, entry: Entry, url: str | None) -> str:
    """Store where the letters of the sender of *entry* are downloaded, or forget it. Returns the address.

    Raises:
        ValueError: The entry has no sender, or the address is no plain ``https://`` address.
    """
    address = web_address(url)
    owner = account_of(owner_id)
    if address and len(address) > 500:
        raise ValueError("The address is too long")
    if entry.source == STATEMENT:
        _account(db, owner, entry.key.split(":")[1]).statement_url = address
        return address or ""
    sender_key = provider_key(entry.sender)[:200]
    if not sender_key:
        raise ValueError("This document has no sender")
    row = db.query(SenderPortal).filter(SenderPortal.owner_id == owner, SenderPortal.sender_key == sender_key).first()
    if address is None:
        if row is not None:
            db.delete(row)
        return ""
    if row is None:
        row = SenderPortal(owner_id=owner, sender_key=sender_key)
        db.add(row)
    row.sender, row.url = entry.sender[:200], address
    db.flush()
    return address


def announce_file(db: Session, owner_id: str | None, key: str, upload_hash: str) -> bool:
    """Remember that the file with *upload_hash* was fetched for an entry. Returns whether it is there already.

    Raises:
        LookupError: The entry is not one of this person's.
        ValueError: Files cannot be fetched for this kind of entry here.
    """
    source, *rest = _parts(key)
    owner = account_of(owner_id)
    if source == MAIL:
        _hint(db, owner_id, *rest)
    elif source == PAYMENT:
        if payments.owned_line(db, owner, _number(rest[0])) is None:
            raise LookupError("Unknown entry")
    elif source == TAX:
        _check_tax(rest)
    else:
        raise ValueError("No file can be handed over for this entry")
    note = _note(db, owner, key)
    note.state, note.upload_hash, note.file_id = UPLOADED, upload_hash, None
    note.updated_at = func.now()
    db.flush()
    record = (
        _own_files(db, owner_id)
        .filter(
            FileRecord.filehash == upload_hash,
            FileRecord.is_duplicate.is_(False),
            FileRecord.ai_metadata.isnot(None),  # else it is still being processed, and arrived() follows
        )
        .first()
    )
    return record is not None and arrived(db, record) > 0


def arrived(db: Session, record: FileRecord) -> int:
    """Tick off what *record* was fetched for, once it is processed. Returns the number of entries. No commit."""
    owner_id = str(record.owner_id) if record.owner_id else None
    notes = (
        db.query(MissingDocumentNote)
        .filter(
            MissingDocumentNote.owner_id == account_of(owner_id),
            MissingDocumentNote.state == UPLOADED,
            MissingDocumentNote.upload_hash == record.filehash,
        )
        .all()
        if record.filehash
        else []
    )
    for note in notes:
        source, *rest = _parts(str(note.entry))
        note.state, note.upload_hash, note.file_id = THERE, None, record.id
        try:
            if source == MAIL:
                _hint(db, owner_id, *rest).state = regular_mail.ARRIVED
            elif source == PAYMENT and owner_id:
                line = payments.owned_line(db, owner_id, _number(rest[0]))
                if line is not None:
                    payments.link(db, line, [int(record.id)])
        except (LookupError, payments.PaymentError):
            logger.info("File %s was fetched for an entry that is gone", record.id)
    db.flush()
    return len(notes)
