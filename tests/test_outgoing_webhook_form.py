"""The form of a webhook destination (#1558) in a real browser: create, copy the key, edit, log and resend."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator

import pytest

from app.api.integrations import _get_owner_id
from app.main import app
from app.models import FileRecord, OutgoingWebhookCall, UserIntegration
from tests.browser import launch_browser
from tests.live_app import live_app

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("public_hosts")]


@pytest.fixture
def page(client, monkeypatch) -> Iterator:
    """The destinations page, signed in as Anna, who runs a Tribe."""
    for module in ("app.api.integrations", "app.views.integrations"):
        monkeypatch.setattr(f"{module}.has_unlimited_destinations", lambda *args, **kwargs: True)
    monkeypatch.setattr("app.views.integrations.get_current_owner_id", lambda request: "anna")
    app.dependency_overrides[_get_owner_id] = lambda: "anna"
    with launch_browser() as browser, live_app(client) as address:
        context = browser.new_context(viewport={"width": 1000, "height": 1000}, locale="de-DE")
        tab = context.new_page()
        tab.on("dialog", lambda dialog: dialog.accept())
        tab.set_default_timeout(10_000)
        tab.problems = []
        tab.on("pageerror", lambda error: tab.problems.append(str(error)))
        tribes = [{"tribe_id": "fam", "name": "Krakau", "role": "admin", "personal": False}]
        tab.route("**/api/tribes", lambda route: route.fulfill(json=tribes))
        tab.goto(address + "/integrations")
        yield tab
    app.dependency_overrides.pop(_get_owner_id, None)


def _shot(page, name: str) -> None:
    """Save a picture when somebody wants to look at the form."""
    if folder := os.environ.get("SCREENSHOT_DIR"):
        page.screenshot(path=f"{folder}/webhook-{name}.png")


def test_create_edit_log_and_resend(page, db_session, monkeypatch):
    page.locator("button[\\@click='openCreateModal()']").first.click()
    page.select_option("#intg-direction", "DESTINATION")
    page.select_option("#intg-type", "OUTGOING_WEBHOOK")
    page.fill("#intg-name", "Post per Mail")
    page.wait_for_selector("#webhook-preset option[value=postmark]", state="attached")
    assert page.input_value("#document-rule-level") == "C"
    page.select_option("#webhook-preset", "postmark")
    assert page.input_value("#webhook-file") == "base64"
    _shot(page, "1-form")
    page.locator("input[type=password]").first.fill("pm-secret")
    page.get_by_role("button", name="Mit Beispieldokument ansehen").click()
    page.wait_for_selector("pre:has-text('Attachments')")
    page.locator("#webhook-template").scroll_into_view_if_needed()
    _shot(page, "2-preview")

    page.fill("#webhook-template", "{{ document.title }")
    page.get_by_role("button", name="Mit Beispieldokument ansehen").click()
    page.wait_for_selector("[role=alert]:has-text('Fehler in Zeile 1')")
    page.fill("#webhook-template", "")
    page.locator("form button[type=submit]").last.click()

    page.wait_for_selector("#webhook-new-key", state="visible")
    key = page.input_value("#webhook-new-key")
    assert key.startswith("whsec_")
    _shot(page, "3-key")
    page.get_by_role("button", name="Schließen").last.click()
    db_session.expire_all()
    row = db_session.query(UserIntegration).one()
    config = json.loads(row.config)
    assert (config["header_names"], config["max_protection_level"]) == (["X-Postmark-Server-Token"], "C")

    record = FileRecord(filehash="h", original_filename="brief.pdf", local_filename="x", file_size=1, owner_id="anna")
    db_session.add(record)
    db_session.flush()
    call = {"integration_id": row.id, "owner_id": "anna", "delivery_id": "d", "event": "document.processed"}
    db_session.add(OutgoingWebhookCall(file_id=record.id, status="given_up", response_status=500, attempt=4, **call))
    db_session.commit()
    queue = []
    monkeypatch.setattr("app.api.outgoing_webhooks.queue_again", lambda db, hook, ids: queue.append(ids) or len(ids))

    page.evaluate(
        "() => { const c = Alpine.$data(document.querySelector('[x-data=\"integrationsDashboard()\"]'));"
        " c.openEditModal(c.integrations[0]); }"
    )
    page.wait_for_selector("li:has-text('HTTP 500')")
    assert page.input_value("#webhook-scope") == ""
    assert page.locator("input[type=password]").first.input_value() == ""
    page.get_by_role("button", name="Zählen").click()
    page.wait_for_selector("text=erneut gesendet würden: 1")
    page.locator("#webhook-hours").scroll_into_view_if_needed()
    _shot(page, "4-log")
    assert queue == []
    page.get_by_role("button", name="Jetzt erneut senden").click()
    page.wait_for_selector("text=erneut gesendet werden: 1")
    assert queue == [[record.id]]

    page.get_by_role("button", name="Neuen Signaturschlüssel erzeugen").click()
    page.wait_for_selector("#webhook-new-key", state="visible")
    assert page.input_value("#webhook-new-key") != key
    assert page.problems == []


def test_a_tribe_webhook_offers_no_personal_choices(page):
    page.locator("button[\\@click='openCreateModal()']").first.click()
    page.select_option("#intg-direction", "DESTINATION")
    page.select_option("#intg-type", "OUTGOING_WEBHOOK")
    page.select_option("#webhook-scope", "fam")
    assert page.input_value("#webhook-scope") == "fam"
    assert page.locator("#tribe-deliveries").count() == 0
    page.set_viewport_size({"width": 360, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    _shot(page, "5-phone")
    assert page.problems == []
