"""The contracts page keeps running contracts apart from those whose letters leave it open. In a real browser."""

import pytest

from app.config import settings
from app.models import Contract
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


def _add(db_session, name: str, status: str) -> None:
    db_session.add(
        Contract(owner_id="anna", provider=name, provider_key=name.lower(), name=name, status=status, source="ai")
    )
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
        assert page.get_by_text("2 without a clear answer").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= 360

        old = page.get_by_role("listitem").filter(has_text="Altes Abo")
        old.get_by_role("button", name="Ended").click()
        page.get_by_text("1 without a clear answer").wait_for()
        assert old.count() == 0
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
