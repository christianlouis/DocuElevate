"""Choose a program for the receipt inbox in a real browser and save a mail destination that can really send."""

import json
import os
from pathlib import Path

import pytest

from app.config import settings
from app.models import UserIntegration
from app.utils.encryption import decrypt_value
from app.utils.receipt_inbox import PROGRAMS
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import signed_in

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


@pytest.fixture
def page(client, db_session, browser, monkeypatch):
    """A page of Alice in the running app, without any request to the outside."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    # The mail server is only stored here; its name must not be looked up.
    monkeypatch.setattr("app.utils.network.find_blocked_integration_host", lambda *args: None)
    with signed_in(client, "alice", interface="classic"), live_app(client) as address:
        context = browser.new_context(base_url=address, locale="en-US", device_scale_factor=2)
        opened = context.new_page()
        opened.set_default_timeout(15_000)
        problems: list[str] = []
        opened.on("pageerror", lambda error: problems.append(str(error)))
        opened.route(lambda url: not url.startswith(address), lambda route: route.abort())
        yield opened
        context.close()
    assert problems == []


def open_mail_form(page):
    """Open the form for a new mail destination and tick the receipt inbox."""
    page.goto("/integrations")
    if page.locator("#cookieNoticeAccept").is_visible():
        page.locator("#cookieNoticeAccept").click()
    page.get_by_role("button", name="Set up Forward by mail").click()
    dialog = page.get_by_role("dialog")
    dialog.locator("#intg-name").fill("")
    dialog.locator("input[type=checkbox][\\@change^='setReceiptInbox']").check()
    return dialog


def picture(page, name: str) -> None:
    """Keep a screenshot when a folder for it is given."""
    if folder := os.environ.get("TEST_SCREENSHOTS"):
        page.screenshot(path=Path(folder) / f"{name}.png")


def test_changing_the_program_replaces_only_its_own_values(page) -> None:
    dialog = open_mail_form(page)
    program, recipient = dialog.locator("#receipt-program"), dialog.locator("#email-to")
    for entry in PROGRAMS:
        program.select_option(entry.key)
        # The page redraws a moment later, so wait for the hint before looking at the fields.
        dialog.locator(f"a[href='{entry.help_url}']").wait_for()
        assert recipient.input_value() == entry.recipient
        assert dialog.locator("#intg-name").input_value() == entry.label
        assert bool(dialog.locator("#email-size-limit").input_value()) is bool(entry.max_message_size_bytes)
        picture(page, f"program-{entry.key}")
    recipient.fill("mine@example.com")
    program.select_option("fastbill")
    dialog.locator("a[href*='support.fastbill.com']").wait_for()
    assert recipient.input_value() == "mine@example.com"
    assert dialog.locator("#email-size-limit").input_value() == ""


def test_a_program_can_be_chosen_from_the_list_of_services(page) -> None:
    page.goto("/integrations")
    page.fill("#catalog-search", "sevdesk")
    page.get_by_role("button", name="Set up sevdesk").click()
    dialog = page.get_by_role("dialog")
    dialog.locator("a[href*='hilfe.sevdesk.de']").wait_for()
    assert dialog.locator("#receipt-program").input_value() == "sevdesk"
    assert dialog.locator("#intg-name").input_value() == "sevdesk"
    assert dialog.locator("#email-to").input_value() == "autobox@sevdesk.email"
    picture(page, "form-sevdesk")


def test_saved_destination_has_all_that_sending_needs(page, db_session) -> None:
    dialog = open_mail_form(page)
    dialog.locator("#receipt-program").select_option("sevdesk")
    dialog.locator("a[href*='hilfe.sevdesk.de']").wait_for()
    dialog.locator("#email-host").fill("smtp.example.com")
    dialog.locator("#email-from").fill("me@example.com")
    dialog.locator("#email-user").fill("me")
    dialog.locator("#email-pass").fill("secret")
    dialog.locator("button[type=submit]").click()
    dialog.wait_for(state="hidden")
    # The list loads again after saving and shares the database connection with this test.
    page.wait_for_load_state("networkidle")

    row = db_session.query(UserIntegration).one()
    config = json.loads(row.config)
    assert row.name == "sevdesk"
    expected = {
        "recipient": "autobox@sevdesk.email",
        "host": "smtp.example.com",
        "port": 587,
        "sender": "me@example.com",
        "use_tls": True,
        "receipt_inbox": True,
        "receipt_program": "sevdesk",
    }
    assert {key: config.get(key) for key in expected} == expected
    assert "secret" not in row.config
    assert json.loads(decrypt_value(row.credentials)) == {"username": "me", "password": "secret"}

    # Editing shows the program again and keeps the stored sign-in when its fields stay empty.
    page.reload()
    page.get_by_role("button", name="Edit sevdesk").first.click()
    dialog = page.get_by_role("dialog")
    assert dialog.locator("#receipt-program").input_value() == "sevdesk"
    dialog.locator("#email-from").fill("other@example.com")
    dialog.locator("button[type=submit]").click()
    dialog.wait_for(state="hidden")
    page.wait_for_load_state("networkidle")
    db_session.expire_all()
    row = db_session.query(UserIntegration).one()
    assert json.loads(row.config)["sender"] == "other@example.com"
    assert json.loads(decrypt_value(row.credentials)) == {"username": "me", "password": "secret"}
