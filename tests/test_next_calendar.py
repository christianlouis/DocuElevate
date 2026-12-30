"""The calendar of "What is coming up" in the new interface."""

import datetime as dt
import re

import pytest

from app.config import settings
from app.models import DocumentFact
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

pytestmark = pytest.mark.integration

MONTH = "/upcoming?view=calendar&month=2031-05"


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr("app.utils.upcoming.cache_get", lambda key: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as browser:
        yield browser


def _task(db, label: str, day: str | None, owner: str = "anna", **fields) -> int:
    letter = make_letter(db, owner, f"Letter about {label}", is_private=True)
    due = dt.date.fromisoformat(day) if day else None
    values = {"kind": "deadline", "source": "ai", "label": label, "due_date": due, **fields}
    fact = DocumentFact(file_id=letter, owner_id=owner, **values)
    db.add(fact)
    db.commit()
    return int(fact.id)


def _open(client, path: str, user: str = "anna") -> str:
    with signed_in(client, user):
        answer = client.get(path)
    assert answer.status_code == 200
    return " ".join(answer.text.split())


def test_a_month_shows_its_tasks_in_whole_weeks(client, db_session, tribe):
    _task(db_session, "Rent", "2031-05-15", kind="payment_due", amount_cents=70000, currency="EUR")
    _task(db_session, "End of April", "2031-04-28")  # the Monday of the first week
    _task(db_session, "Mid April", "2031-04-20")
    _task(db_session, "Closed", "2031-05-16", status="done")
    html = _open(client, MONTH)
    assert "May 2031" in html
    assert re.findall(r'data-day="([^"]+)"', html) == ["2031-04-28", "2031-05-15"]
    assert 'data-day="2031-05-15" aria-pressed="true"' in html  # the first day of this month, not of the week before
    assert "700.00 €" in html
    assert "Mid April" not in html and "Closed" not in html
    assert "month=2031-04" in html and "month=2031-06" in html


def test_what_has_no_place_in_the_month_is_counted(client, db_session, tribe):
    _task(db_session, "Long ago", "2020-01-10")
    _task(db_session, "Some day", None)
    html = _open(client, MONTH)
    assert "Nothing is coming up this month." in html
    assert re.search(r"Overdue from earlier</strong><span[^>]*>1<", html)
    assert re.search(r"<strong>[^<]*</strong><span>1</span>", html)
    assert "Next date" not in html
    _task(db_session, "Later", "2031-08-02")
    assert "day=2031-08-02" in _open(client, MONTH)


def test_nobody_sees_the_tasks_of_others(client, db_session, tribe):
    _task(db_session, "Private matter of Ben", "2031-05-15", owner="ben")
    assert "Private matter" not in _open(client, MONTH)
    assert "Private matter" in _open(client, MONTH, "ben")


@pytest.mark.parametrize(
    "query", ["", "&month=nonsense", "&month=2031-13", "&month=0001-01", "&month=9999-12", "&day=2031-02-31"]
)
def test_a_wrong_month_opens_the_current_one(client, db_session, tribe, query):
    html = _open(client, f"/upcoming?view=calendar{query}")
    assert f'data-month="{dt.date.today():%Y-%m}"' in html


def test_both_views_lead_to_each_other_and_classic_stays(client, db_session, tribe):
    _task(db_session, "Rent", "2031-05-15")
    assert 'href="/upcoming?view=calendar"' in _open(client, "/upcoming")
    assert '<a href="/upcoming">List</a>' in _open(client, MONTH)
    assert "data-month=" not in _open(client, f"{MONTH}&ui=classic")
    assert "data-month=" not in _open(client, "/upcoming?view=calendar&status=done")


def test_working_through_a_day(client, db_session, tribe, browser):
    ids = [_task(db_session, f"Task {number}", "2031-05-15") for number in range(1, 5)]
    _task(db_session, "Dentist", "2031-05-20")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.goto(address + MONTH)
        day, other = page.locator('[data-day="2031-05-15"]'), page.locator('[data-day="2031-05-20"]')
        assert page.locator(".month th").first.inner_text() == "Mon"
        assert day.locator(".entry:visible").count() == 2 and day.locator(".more").inner_text() == "+2"

        page.get_by_role("button", name="Done: Task 1").click()
        assert day.locator(".entry:visible").all_inner_texts() == ["Task 2", "Task 3", "Task 4"]
        assert not day.locator(".more").is_visible()

        # Taking it back leads to its day again.
        other.click()
        assert page.locator('[data-tasks="2031-05-20"]').is_visible()
        page.get_by_role("button", name="Undo").click()
        assert day.get_attribute("aria-pressed") == "true"
        assert day.locator(".more").inner_text() == "+2"

        # The last task of a day; a reload opens the day that was chosen.
        other.click()
        page.get_by_role("button", name="Done: Dentist").click()
        page.get_by_text("Nothing is open on this day any more.").wait_for()
        day.click()
        assert not page.locator("#nothing").is_visible()
        page.locator('.chips a[href="/upcoming"]').click()
        page.wait_for_url("**/upcoming")
        page.go_back()
        page.wait_for_url("**day=2031-05-15")
        page.reload()
        assert page.locator('[data-tasks="2031-05-15"]').is_visible()
        assert other.count() == 0
    db_session.expire_all()
    assert db_session.get(DocumentFact, ids[0]).status == "open"


def test_a_phone_shows_how_many(client, db_session, tribe, browser):
    for number in range(3):
        _task(db_session, f"Task {number}", "2031-05-15")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(address + MONTH)
        assert page.locator('[data-day="2031-05-15"] .howmany').inner_text() == "3"
        assert page.locator(".entry:visible").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
