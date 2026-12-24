"""The dashboard forms of Azure Storage and Box in a real browser."""

import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import UserIntegration
from app.utils.azure_storage import AzureStorageError
from tests.browser import launch_browser

SAS = "sv=2025-01-05&sr=c&sp=cw&se=2999-01-01T00:00:00Z&sig=abc"


@pytest.fixture
def open_dashboard(client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], Any]]:
    """Open the dashboard; every request goes through the app and its test database."""
    monkeypatch.setattr("app.api.integrations.get_current_owner_id", lambda request: "alice")
    monkeypatch.setattr(settings, "box_client_id", "operator-app")
    monkeypatch.setattr(settings, "box_client_secret", "operator-secret")

    def serve(route: Any) -> None:
        request = route.request
        if not request.url.startswith("http://localhost/"):
            return route.abort()
        answer = client.request(
            request.method,
            request.url,
            headers=request.headers,
            content=request.post_data_buffer,
            follow_redirects=False,
        )
        kind = answer.headers.get("content-type")
        return route.fulfill(status=answer.status_code, body=answer.content, content_type=kind)

    with launch_browser() as browser:

        def go() -> Any:
            page = browser.new_page(locale="en-US")
            page.route("**/*", serve)
            page.goto("http://localhost/integrations")
            page.locator("#cookieNoticeAccept").click()
            return page

        yield go


def _add(page: Any, kind: str) -> Any:
    page.evaluate(
        """kind => {
            const data = Alpine.$data([...document.querySelectorAll('[x-data]')]
                .find(e => e.getAttribute('x-data').startsWith('integrationsDashboard')));
            data.openCreateModal(); data.form.direction = 'DESTINATION'; data.onDirectionChange();
            data.form.integration_type = kind; data.onTypeChange();
        }""",
        kind,
    )
    return page.get_by_role("dialog").first


@pytest.mark.integration
def test_azure_storage_can_be_tested_saved_and_edited(open_dashboard, db_session):
    page = open_dashboard()
    dialog = _add(page, "AZURE_STORAGE")
    dialog.locator("input[x-model='form.name']").fill("Archive")
    dialog.get_by_label("Storage account").fill("familypost")
    dialog.get_by_label("Container").fill("documents")
    dialog.get_by_label("Access key or shared access signature").fill(SAS)
    with patch("app.api.integrations.check_connection", return_value="ok") as check:
        dialog.get_by_role("button", name="Test Connection", exact=True).click()
        dialog.get_by_text("The container can be reached").wait_for()
        assert check.call_args.args[1] == {"access_key": SAS}
        dialog.locator("button[type=submit]").click()
        dialog.wait_for(state="hidden")
        row = db_session.query(UserIntegration).one()
        assert json.loads(row.config)["account_name"] == "familypost"

        page.get_by_role("button", name="Edit Archive").first.click()
        dialog = page.get_by_role("dialog").first
        assert dialog.get_by_label("Access key or shared access signature").input_value() == ""
        check.side_effect = AzureStorageError("no_container", "gone")
        dialog.get_by_role("button", name="Test Connection", exact=True).click()
        dialog.get_by_text("There is no container with this name").wait_for()
        assert check.call_args.args[1] == {"access_key": SAS}, "the stored signature is used"


@pytest.mark.integration
def test_box_leads_to_the_sign_in_after_saving(open_dashboard, db_session):
    page = open_dashboard()
    dialog = _add(page, "BOX")
    dialog.locator("input[x-model='form.name']").fill("My Box")
    dialog.get_by_text("Save and connect Box").wait_for()
    page.route("**/box-setup*", lambda route: route.fulfill(status=200, body="Box sign-in"))
    dialog.locator("button[type=submit]").click()
    page.wait_for_url("**/box-setup*")
    row_id = db_session.query(UserIntegration.id).scalar()
    assert page.url.endswith(f"/box-setup?integration_id={row_id}")
