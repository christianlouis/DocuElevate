"""The emergency folder in a real browser: choose documents, name a person, refuse, and open the link (#1543)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import EmergencyContact, EmergencyDocument, EmergencyFolder
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.test_emergency_folder import (  # noqa: F401 - fixtures
    FRIEND,
    _later,
    _pdf,
    _settings,
    _token,
    db,
    folder,
    mails,
    person,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def test_from_the_first_document_to_the_open_folder(browser, client: TestClient, db: Session, person, mails, tmp_path):  # noqa: F811
    _pdf(db, str(tmp_path), document_title="Living will")
    problems: list[str] = []
    context = browser.new_context(locale="en-US", viewport={"width": 390, "height": 844}, service_workers="block")
    page = context.new_page()
    page.set_default_timeout(20000)
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    with live_app(client) as address:
        page.goto(address + "/account/emergency-folder")
        page.get_by_label("Add a document").fill("living")
        page.get_by_role("button", name="Add: Living will").click()
        page.get_by_role("link", name="Living will").wait_for()
        assert db.query(EmergencyDocument).count() == 1

        page.locator("#emergency-wait").select_option("3")
        page.locator("#emergency-note").fill("Call my sister first.")
        page.get_by_role("button", name="Save").click()
        page.get_by_text("Saved", exact=False).first.wait_for()
        assert db.query(EmergencyFolder).one().wait_days == 3

        page.locator("#emergency-name").fill("Vera")
        page.locator("#emergency-email").fill(FRIEND)
        page.locator("#emergency-email").press("Enter")
        page.get_by_text(FRIEND).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        visitor = context.new_page()
        visitor.set_default_timeout(20000)
        visitor.goto(f"{address}/emergency/{_token(mails)}")
        assert "Living will" not in visitor.content()
        visitor.locator("form button").click()
        visitor.get_by_role("status").wait_for()
        contact = db.query(EmergencyContact).one()
        assert contact.status == "waiting"

        page.reload()
        page.get_by_role("button", name="Refuse").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        _later(db, contact, days=3, minutes=1)
        folder.advance(db)
        visitor.goto(f"{address}/emergency/{_token(mails)}")
        visitor.get_by_text("Living will").wait_for()
        assert "Call my sister first." in visitor.content()
        assert visitor.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        context.close()
    assert problems == []
