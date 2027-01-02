"""Buttons that did nothing in a real browser, although every other test of the page passed."""

import pytest

from app.config import settings
from app.models import ImapIngestionProfile, SettingsAuditLog
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import signed_in

pytestmark = pytest.mark.integration


@pytest.fixture
def accounts(client, monkeypatch):
    """Switch sign-in on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _visit(browser, address: str):
    page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
    page.set_default_timeout(15000)
    page.goto(address)
    return page


def test_attachment_profiles_open_and_can_be_created(client, db_session, accounts, browser, monkeypatch):
    """The list of profiles, the form and the delete question belong to the page's own component."""
    monkeypatch.setattr("app.views.imap_accounts._get_max_mailboxes", lambda tier: 5)
    with signed_in(client, "anna", interface="classic"), live_app(client) as address:
        page = _visit(browser, address + "/imap-accounts")
        page.get_by_role("button", name="Add mailbox").first.click()
        page.get_by_role("button", name="Manage profiles").click()
        panel = page.locator('[x-show="showProfilesSection"]')
        panel.wait_for()
        panel.locator('button[\\@click="openProfileModal(null)"]').click()
        form = page.locator('[x-show="profileModalOpen"]')
        form.locator("input[type=text]").first.fill("Only invoices")
        form.locator("input[type=checkbox]").first.check()
        form.locator("button[type=submit]").click()
        panel.get_by_text("Only invoices").wait_for()
    assert db_session.query(ImapIngestionProfile).filter_by(name="Only invoices").one().owner_id == "anna"


def test_a_value_with_an_apostrophe_can_be_reverted(client, db_session, accounts, browser):
    """A stored value is a value in the button, never a part of its script."""
    value = "Anna's'); window.ran = true; ('"
    db_session.add(SettingsAuditLog(key="site_name", old_value=value, new_value="x", changed_by="a", action="update"))
    db_session.commit()
    questions: list[str] = []
    with signed_in(client, "admin", interface="classic", is_admin=True), live_app(client) as address:
        page = _visit(browser, address + "/admin/settings/audit-log")
        page.on("dialog", lambda dialog: (questions.append(dialog.message), dialog.dismiss()))
        page.locator("tbody button").click()
        assert page.evaluate("window.ran") is None
    assert len(questions) == 1
    assert value in questions[0]
