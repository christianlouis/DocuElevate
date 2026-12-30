"""The contracts page keeps running contracts apart from those whose letters leave it open. In a real browser."""

import pytest

from app.config import settings
from app.models import Contract, TaxPerson
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


@pytest.fixture
def anna(db_session, monkeypatch):
    for name in ("multi_user_enabled", "auth_enabled"):
        monkeypatch.setattr(settings, name, True)
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag"}, admin="anna")


def _add(db_session, name: str, status: str, **more) -> None:
    fields = {"owner_id": "anna", "provider": name, "provider_key": name.lower(), "name": name, "source": "ai", **more}
    db_session.add(Contract(status=status, **fields))
    db_session.commit()


@pytest.mark.integration
def test_unclear_contracts_have_their_own_list(client, db_session, anna, browser) -> None:
    _add(db_session, "Seestrom", "active")
    _add(db_session, "Wanderheft", "suggested")
    _add(db_session, "Altes Abo", "suggested")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 360, "height": 800}).new_page()
        page.goto(address + "/contracts")
        page.get_by_text("Seestrom", exact=True).first.wait_for()
        assert page.get_by_text("Wanderheft", exact=True).count() == 0

        page.get_by_role("button", name="Unclear").click()
        page.get_by_text("Wanderheft", exact=True).first.wait_for()
        assert page.get_by_text("Seestrom", exact=True).count() == 0
        assert page.get_by_text("You do not have to do anything here").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= 360

        old = page.get_by_role("listitem").filter(has_text="Altes Abo")
        old.get_by_role("button", name="Ended").click()
        old.wait_for(state="detached")
        page.get_by_role("button", name="Confirm").click()
        page.get_by_text("Nothing here.").wait_for()
        page.get_by_role("button", name="Current").click()
        page.get_by_text("Wanderheft", exact=True).first.wait_for()


@pytest.mark.integration
def test_the_page_opens_with_the_suggestions_when_nothing_is_confirmed(client, db_session, anna, browser) -> None:
    _add(db_session, "Wanderheft", "suggested")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_page()
        page.goto(address + "/contracts")
        page.get_by_text("Wanderheft", exact=True).first.wait_for()


@pytest.mark.integration
def test_two_contracts_are_merged_and_taken_apart_on_a_phone(client, db_session, anna, browser) -> None:
    for name in ("Seestrom", "Wanderheft", "Bergbahn", "Waldgas", "Talfunk", "Inselrad"):
        _add(db_session, name, "active")
    _add(db_session, "Seestrom Tarif", "suggested")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 360, "height": 800}).new_page()
        page.goto(address + "/contracts")
        page.locator("#cookieNoticeAccept").click()
        page.locator("li", has_text="Seestrom").get_by_role("button", name="Merge").click()
        picker = page.get_by_role("group", name="Which contract is the same as")
        choices = picker.get_by_role("listitem")
        assert choices.count() == 5 and "Seestrom Tarif" in choices.first.inner_text()
        picker.get_by_label("Search other contracts").fill("talf")
        assert choices.count() == 1
        picker.get_by_label("Search other contracts").fill("")
        assert page.evaluate("document.documentElement.scrollWidth") <= 360
        choices.first.get_by_role("button").click()

        page.get_by_text("The two are one contract now.").wait_for()
        page.get_by_text("Merged with: Seestrom Tarif").wait_for()
        page.get_by_role("status").get_by_role("button", name="Undo").click()
        page.get_by_text("Merged with: Seestrom Tarif").wait_for(state="detached")
        page.get_by_role("button", name="Unclear").click()
        page.get_by_text("Seestrom Tarif", exact=True).first.wait_for()


@pytest.mark.integration
def test_costs_are_shown_by_person(client, db_session, anna, browser) -> None:
    db_session.add(TaxPerson(owner_id="anna", name="Gerda Berg"))
    price = {"price_cents": 1200, "currency": "EUR", "period": "month"}
    _add(db_session, "Seestrom", "active", holder="Anna Sonntag", **price)
    _add(db_session, "Wanderheft", "active", holder="Gerda Berg", **price)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 360, "height": 800}).new_page()
        page.goto(address + "/contracts")
        costs = page.get_by_role("list", name="Monthly costs by person")
        costs.get_by_role("button", name="Gerda Berg").wait_for()
        assert costs.get_by_role("listitem").count() == 2 and "12.00" in costs.inner_text()
        costs.get_by_role("button", name="Gerda Berg").click()
        page.get_by_role("heading", name="Gerda Berg").wait_for()
        assert page.get_by_role("button", name="By person").get_attribute("aria-pressed") == "true"
        assert page.evaluate("document.documentElement.scrollWidth") <= 360
        page.reload()  # the choice is remembered
        page.get_by_role("heading", name="Anna Sonntag").wait_for()

        page.locator("li", has_text="Wanderheft").get_by_role("button", name="Edit").click()
        page.locator("select:visible", has_text="As the letters say").select_option(label="Anna Sonntag")
        page.locator("form:visible").get_by_role("button", name="Save").click()
        page.get_by_role("heading", name="Gerda Berg").wait_for(state="detached")
