"""What a payment reminder is about (#1940): its invoices, whether they were paid, the fee, and no amount twice."""

import datetime as dt
from itertools import count
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AttentionItem, BankLine, DocumentFact, FileRecord, FinancialAccount, Matter, PaymentLink
from app.services import matters
from app.services import payment_matching as pm
from app.services.payment_reminders import claims_of, describe, describe_extra, is_payment_reminder, replaced_payments
from app.utils import fact_reminders
from app.utils.attention_items import KIND_FACT_DUE, produce_due_facts
from app.utils.calendar_feed import build_ics
from app.utils.decision_cards import card_details
from app.utils.upcoming import upcoming_count, upcoming_list
from tests.next_pages import signed_in
from tests.test_matters import _letter, people  # noqa: F401

pytestmark = pytest.mark.integration

TODAY = dt.date.today()
numbers = count(1)


def _day(days: int) -> dt.date:
    return TODAY + dt.timedelta(days=days)


def _ask(
    db: Session, text: str, ago: int, cents: int | None, due: int | None, kind: str = "Rechnung", **extra
) -> FileRecord:
    """A letter that arrived *ago* days ago and asks for *cents* in *due* days from today."""
    record = _letter(db, text, day=_day(-ago), kind=kind, attach=False, **extra)
    db.add(
        DocumentFact(
            file_id=record.id, owner_id=record.owner_id, kind="payment_due", label=text[:20], amount_cents=cents,
            currency="EUR", due_date=None if due is None else _day(due),
        )
    )  # fmt: skip
    db.commit()
    matters.attach(db, record)
    db.commit()
    return record


def _invoice(db: Session, number: str = "RE-2026-471", cents: int | None = 48000, **more) -> FileRecord:
    return _ask(db, f"Rechnungsnummer: {number}", **{"ago": 30, "cents": cents, "due": -5, **more})


def _reminder(db: Session, *numbers_: str, cents: int | None = 48500, **more) -> FileRecord:
    text = "Mahnung " + "\n".join(f"Rechnung Nr. {number}" for number in numbers_ or ("RE-2026-471",))
    return _ask(db, text, **{"ago": 3, "cents": cents, "due": 5, "kind": "Mahnung", **more})


def _booking(db: Session, ago: int, cents: int = -100, owner: str = "anna") -> BankLine:
    account = db.query(FinancialAccount).filter_by(owner_id=owner).first()
    if account is None:
        account = FinancialAccount(owner_id=owner, label="Giro", purpose="private", status="confirmed")
        db.add(account)
        db.flush()
    line = BankLine(
        account_id=account.id, owner_id=owner, booking_date=_day(-ago), amount_cents=cents, line_hash=str(next(numbers))
    )
    db.add(line)
    db.commit()
    return line


def _pay(db: Session, record: FileRecord, ago: int, cents: int) -> BankLine:
    line = _booking(db, ago, -cents)
    pm.link(db, line, [record.id])
    db.commit()
    return line


def _claim(db: Session, record: FileRecord):
    matter = matters.linked_matter(db, record.id)
    return claims_of(db, matter.id, matter.owner_id)[-1]


def _coming(db: Session) -> list[int]:
    return [item["file_id"] for item in upcoming_list(db, MagicMock(), "anna")["items"]]


@pytest.fixture(autouse=True)
def one_person(monkeypatch):
    monkeypatch.setattr("app.utils.upcoming.own_files", lambda query, request, owner: query)


def test_paid(db_session: Session) -> None:
    invoice = _invoice(db_session)
    _pay(db_session, invoice, 10, 48000)
    reminder = _reminder(db_session)
    claim = _claim(db_session, reminder)
    assert [(one.letter.id, one.state, one.day) for one in claim.invoices] == [(invoice.id, "paid", _day(-10))]
    assert claim.extra_cents == 500 and "5.00" in describe_extra(claim, "en")
    assert "according to the bank statement" in describe(claim.invoices[0], claim.statement_day, "en")
    # Paid before the reminder was written: nothing is due any more.
    assert _coming(db_session) == []


def test_not_paid(db_session: Session) -> None:
    _invoice(db_session)
    _booking(db_session, 40)
    _booking(db_session, 2)
    claim = _claim(db_session, _reminder(db_session))
    assert [one.state for one in claim.invoices] == ["unpaid"] and claim.statement_day == _day(-2)
    assert "No payment found" in describe(claim.invoices[0], claim.statement_day, "en")


def test_not_known(db_session: Session) -> None:
    _invoice(db_session)
    reminder = _reminder(db_session)
    _booking(db_session, 1, owner="ben")  # somebody else's statement says nothing
    claim = _claim(db_session, reminder)
    assert claim.invoices[0].state == "unknown"
    assert "there are no bank statements" in describe(claim.invoices[0], claim.statement_day, "en")
    _booking(db_session, 40)  # older than the invoice
    claim = _claim(db_session, reminder)
    assert claim.invoices[0].state == "unknown"
    assert "bank statements end on" in describe(claim.invoices[0], claim.statement_day, "en")


def test_statements_that_begin_after_the_invoice_do_not_say_unpaid(db_session: Session) -> None:
    _invoice(db_session)
    reminder = _reminder(db_session)
    _booking(db_session, 2)
    claim = _claim(db_session, reminder)
    assert (claim.invoices[0].state, claim.invoices[0].gap_until) == ("unknown", _day(-2))
    assert "bank statements only begin on" in describe(claim.invoices[0], claim.statement_day, "en")


def test_a_suggested_payment_is_not_called_unpaid(db_session: Session) -> None:
    invoice = _invoice(db_session)
    reminder = _reminder(db_session)
    line = _booking(db_session, 2, -48000)
    link = PaymentLink(owner_id="anna", line_id=line.id, file_id=invoice.id, status="suggested", rule="similar")
    db_session.add(link)
    db_session.commit()
    assert _claim(db_session, reminder).invoices[0].state == "check"
    link.status = "linked"  # as before payments closed invoices: the invoice is still open
    db_session.commit()
    assert _claim(db_session, reminder).invoices[0].state == "paid"


def test_marked_as_paid_by_the_person(db_session: Session) -> None:
    invoice = _invoice(db_session)
    fact = db_session.query(DocumentFact).filter_by(file_id=invoice.id).one()
    fact.status, fact.resolved_at = "done", dt.datetime.now(dt.timezone.utc)
    db_session.commit()
    claim = _claim(db_session, _reminder(db_session))
    assert (claim.invoices[0].state, claim.invoices[0].by_bank) == ("paid", False)
    assert "Marked as paid on" in describe(claim.invoices[0], claim.statement_day, "en")


def test_the_amount_is_coming_once(db_session: Session, monkeypatch) -> None:
    invoice, reminder = _invoice(db_session, due=1), _reminder(db_session, due=1)
    assert _coming(db_session) == [reminder.id]
    assert upcoming_count(db_session, MagicMock(), "anna", TODAY) == 1
    assert [one.fact.file_id for one in fact_reminders.collect(db_session, TODAY)["anna"]] == [reminder.id]
    calendar = build_ics(db_session, "anna", "https://x.test")
    assert f"/files/{reminder.id}" in calendar and f"/files/{invoice.id}" not in calendar
    # Taken out of the matter, the invoice stands for itself again: nothing about it was changed.
    matters.take_out(db_session, reminder)
    db_session.commit()
    assert sorted(_coming(db_session)) == [invoice.id, reminder.id]


def test_one_question_and_the_card_says_whether_it_was_paid(db_session: Session) -> None:
    invoice = _invoice(db_session, due=2)
    produce_due_facts(db_session, TODAY)
    reminder = _reminder(db_session, due=5)
    produce_due_facts(db_session, TODAY)
    items = db_session.query(AttentionItem).filter_by(kind=KIND_FACT_DUE).order_by(AttentionItem.id).all()
    assert [(item.file_id, item.state) for item in items] == [(invoice.id, "obsolete"), (reminder.id, "open")]
    background = card_details(db_session, items[1], reminder, "en").background
    assert "Not known whether it was paid" in background and "5.00" in background


def test_a_second_reminder_replaces_the_first(db_session: Session) -> None:
    _invoice(db_session)
    _reminder(db_session, ago=10, due=-2)
    last = _reminder(db_session, cents=49000, ago=1)
    assert _coming(db_session) == [last.id]
    assert _claim(db_session, last).extra_cents == 1000


def test_a_reminder_without_a_date_leaves_the_invoice(db_session: Session) -> None:
    invoice = _invoice(db_session)
    _reminder(db_session, due=None)
    assert _coming(db_session) == [invoice.id]


@pytest.mark.parametrize("cents", [None, 9900])
def test_an_amount_that_does_not_fit_hides_nothing(db_session: Session, cents) -> None:
    invoice, reminder = _invoice(db_session), _reminder(db_session, cents=cents)
    assert sorted(_coming(db_session)) == [invoice.id, reminder.id]
    assert _claim(db_session, reminder).extra_cents is None


def test_one_reminder_for_two_invoices(db_session: Session) -> None:
    first = _invoice(db_session, "RE-2026-471", 10000)
    second = _invoice(db_session, "RE-2026-582", 5000, ago=25)
    reminder = _reminder(db_session, "RE-2026-471", "RE-2026-582", cents=15500)
    assert len({matters.linked_matter(db_session, one.id).id for one in (first, second, reminder)}) == 1
    _pay(db_session, first, 2, 10000)
    _booking(db_session, 40)
    claim = _claim(db_session, reminder)
    assert [one.state for one in claim.invoices] == ["paid", "unpaid"] and claim.extra_cents == 500
    assert _coming(db_session) == [reminder.id]


def test_only_the_part_that_is_still_open_counts(db_session: Session) -> None:
    first = _invoice(db_session, "RE-2026-471", 10000)
    _invoice(db_session, "RE-2026-582", 5000, ago=25)
    _pay(db_session, first, 9, 10000)
    assert _claim(db_session, _reminder(db_session, "RE-2026-471", "RE-2026-582", cents=5250)).extra_cents == 250


def test_a_payment_closes_the_matter_and_undo_opens_it(db_session: Session) -> None:
    invoice, reminder = _invoice(db_session), _reminder(db_session, cents=48000)
    line = _pay(db_session, invoice, 1, 48000)
    matter = matters.linked_matter(db_session, invoice.id)
    assert (matter.state, matter.done_reason, matter.state_source) == ("done", "paid", "rule")
    assert _coming(db_session) == []
    pm.undo(db_session, line)
    db_session.commit()
    assert (matter.state, matter.done_reason) == ("open", None) and _coming(db_session) == [reminder.id]


def test_a_fee_that_is_still_open_keeps_the_matter_open(db_session: Session) -> None:
    invoice, reminder = _invoice(db_session), _reminder(db_session)
    _pay(db_session, invoice, 1, 48000)  # after the reminder, without its fee
    matter = matters.linked_matter(db_session, invoice.id)
    assert matter.state == "open" and _coming(db_session) == [reminder.id]
    _pay(db_session, reminder, 0, 48500)
    assert (matter.state, matter.done_reason) == ("done", "paid")


def test_paying_the_reminder_settles_the_invoice(db_session: Session) -> None:
    invoice, reminder = _invoice(db_session), _reminder(db_session)
    _pay(db_session, reminder, 1, 48500)
    assert matters.linked_matter(db_session, invoice.id).done_reason == "paid" and _coming(db_session) == []


def test_another_open_date_keeps_the_matter_open(db_session: Session) -> None:
    invoice = _invoice(db_session)
    _reminder(db_session, cents=48000)
    db_session.add(DocumentFact(file_id=invoice.id, owner_id="anna", kind="deadline", label="x", due_date=_day(9)))
    db_session.commit()
    _pay(db_session, invoice, 1, 48000)
    assert matters.linked_matter(db_session, invoice.id).state == "open"


def test_a_settled_reminder_does_not_keep_the_matter_open_forever(db_session: Session) -> None:
    _pay(db_session, _invoice(db_session), 10, 48000)
    _reminder(db_session)
    assert db_session.query(Matter).one().state == "open"
    assert matters.close_quiet(db_session, _day(100)) == 1


def test_letters_without_a_reminder_change_nothing(db_session: Session) -> None:
    first = _invoice(db_session)
    second = _ask(db_session, "Korrektur zu Rechnung Nr. RE-2026-471", 3, 40000, 5, "Rechnung")
    assert matters.linked_matter(db_session, first.id) is not None
    assert replaced_payments(db_session) == frozenset()
    assert sorted(_coming(db_session)) == [first.id, second.id]


@pytest.mark.parametrize(
    "kind,title,expected",
    [
        ("Mahnung", "", True),
        ("2. Mahnung", "", True),
        ("Zahlungserinnerung", "", True),
        ("Payment Reminder", "", True),
        ("Inkasso", "", True),
        ("Mahnbescheid", "", True),
        ("Brief", "Mahnung zu RE 1", True),
        ("Rechnung", "Rechnung 1", False),
        ("Terminerinnerung", "", False),
        ("Brief", "Antwort auf deine Mahnung", False),
        ("Abmahnung", "Abmahnung", False),
    ],
)
def test_what_a_reminder_is(kind: str, title: str, expected: bool) -> None:
    assert is_payment_reminder(kind, title) is expected


def test_the_page_shows_it_to_the_owner_alone(client, db_session: Session, monkeypatch, people) -> None:  # noqa: F811
    monkeypatch.undo()
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    for name, value in (("ui_interface_mode", "optional"), ("multi_user_enabled", True), ("auth_enabled", True)):
        monkeypatch.setattr(settings, name, value)
    invoice = _invoice(db_session)
    _pay(db_session, invoice, 10, 48000)
    matter = matters.linked_matter(db_session, _reminder(db_session).id)
    pages = {}
    for person in ("anna", "ben"):
        with signed_in(client, person):
            pages[person] = client.get(f"/matters/{matter.id}", headers={"Accept-Language": "en"})
    assert [page.status_code for page in pages.values()] == [200, 200]
    assert f'data-invoice="{invoice.id}" data-paid="paid"' in pages["anna"].text
    assert "The reminder asks for" in pages["anna"].text and "Nothing is open" in pages["anna"].text
    for text in ("data-invoice", "bank statement", "The reminder asks for"):
        assert text not in pages["ben"].text
