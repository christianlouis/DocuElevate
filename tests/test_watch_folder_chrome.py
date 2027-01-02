"""Exercise the Watch Folder dashboard and API together in headless Google Chrome.

With Chrome and the dev requirements installed, run from the repository root:

    python -m pip install playwright
    pytest tests/test_watch_folder_chrome.py -q --no-cov

No network services or real Dropbox credentials are needed.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Route, expect, sync_playwright

_SUCCESS = "Dropbox folder is accessible."


@pytest.mark.e2e
def test_watch_folder_connection_messages_in_chrome(client: TestClient) -> None:
    """Test saved, edited and unsaved sources without exposing the saved OAuth grant."""

    def serve_dashboard(route: Route) -> None:
        """Send Chrome's requests through the app and its isolated test database."""
        request = route.request
        if request.url.startswith("http://localhost/"):
            response = client.request(
                request.method, request.url, headers=request.headers, content=request.post_data_buffer
            )
            assert "fake-refresh-grant" not in request.url
            assert b"fake-refresh-grant" not in (request.post_data_buffer or b"")
            assert b"fake-refresh-grant" not in response.content
            route.fulfill(
                status=response.status_code, body=response.content, content_type=response.headers.get("content-type")
            )
        else:
            route.abort()

    with (
        patch("app.auth.get_current_user", return_value={"sub": "watch-owner"}),
        patch("dropbox.Dropbox") as dropbox,
        sync_playwright() as playwright,
    ):
        credentials = {"app_key": "test-key", "app_secret": "test-secret", "refresh_token": "fake-refresh-grant"}
        for name, grant in (("Receipts", credentials), ("Pending", None)):
            created = client.post(
                "/api/integrations/",
                json={
                    "direction": "SOURCE",
                    "integration_type": "WATCH_FOLDER",
                    "name": name,
                    "config": {"source_type": "dropbox", "folder_path": "/Receipts"},
                    "credentials": grant,
                },
            )
            assert created.status_code == 201

        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(locale="en-US")
        page.route("**/*", serve_dashboard)
        page.goto("http://localhost/integrations")
        page.locator("#cookieNoticeAccept").click()

        # There is nothing to test before the sign-in (#1040).
        expect(page.get_by_role("button", name="Test connection for Pending")).to_be_hidden()
        expect(page.get_by_role("link", name="Authorize Pending")).to_be_visible()
        dropbox.assert_not_called()

        page.get_by_role("button", name="More actions for Receipts").click()
        page.get_by_role("button", name="Test connection for Receipts").click()
        expect(page.get_by_role("status").filter(has_text=_SUCCESS)).to_be_visible()
        dropbox.return_value.files_list_folder.assert_called_once_with("/Receipts", limit=1)

        page.get_by_role("button", name="Edit Receipts").click()
        dialog = page.get_by_role("dialog")
        test_button = dialog.get_by_role("button", name="Test Connection", exact=True)
        test_button.click()
        expect(dialog.get_by_role("status")).to_contain_text(_SUCCESS)
        dialog.locator("#wf-dbx-folder").fill("/Changed")
        expect(dialog.get_by_role("status")).to_have_count(0)
        with page.expect_response("**/api/integrations/test"):
            test_button.click()
        expect(dialog.get_by_role("status")).to_contain_text(_SUCCESS)
        dropbox.return_value.files_list_folder.assert_called_with("/Changed", limit=1)

        dropbox.return_value.files_list_folder.side_effect = TimeoutError("fake-refresh-grant")
        test_button.click()
        expect(dialog.get_by_role("status")).to_contain_text("Could not reach Dropbox")
        dropbox.return_value.files_list_folder.side_effect = None
        dialog.locator("#wf-dbx-folder").fill("relative-path")
        test_button.click()
        expect(dialog.get_by_role("status")).to_contain_text("The Dropbox folder was not found or is inaccessible")
        dialog.get_by_role("button", name="Cancel", exact=True).click()

        with page.expect_response("**/api/integrations/*/test"):
            page.get_by_role("button", name="More actions for Receipts").click()
            page.get_by_role("button", name="Test connection for Receipts").click()
        dropbox.return_value.files_list_folder.assert_called_with("/Receipts", limit=1)

        page.get_by_role("button", name="Set up Watched folder", exact=True).click()
        dialog.locator("#wf-source-type").select_option("dropbox")
        expect(test_button).to_be_hidden()
        expect(dialog.get_by_role("button", name="Save and connect Dropbox")).to_be_visible()
        dialog.locator("#wf-source-type").select_option("s3")
        expect(dialog.get_by_role("status")).to_have_count(0)
        test_button.click()
        expect(dialog.get_by_role("status")).to_contain_text("The S3 configuration is incomplete")
        dialog.locator("#wf-source-type").select_option("local")
        dialog.locator("#wf-path").fill("/worker/inbox")
        test_button.click()
        expect(dialog.get_by_role("status")).to_contain_text("The worker checks folder access")
        expect(dialog.get_by_role("status")).not_to_contain_text("Connection successful")
        browser.close()


@pytest.mark.e2e
def test_edit_window_tests_a_saved_destination_in_chrome(client: TestClient) -> None:
    """The edit window tests a saved Dropbox destination although it never receives the stored sign-in."""

    def serve_dashboard(route: Route) -> None:
        """Send Chrome's requests through the app and its isolated test database."""
        request = route.request
        if not request.url.startswith("http://localhost/"):
            route.abort()
            return
        response = client.request(
            request.method, request.url, headers=request.headers, content=request.post_data_buffer
        )
        assert b"fake-refresh-grant" not in response.content
        route.fulfill(
            status=response.status_code, body=response.content, content_type=response.headers.get("content-type")
        )

    tester = MagicMock(return_value={"success": True, "message": "Dropbox connection successful"})
    with (
        patch("app.auth.get_current_user", return_value={"sub": "destination-owner"}),
        patch.dict("app.api.integrations._CONNECTION_TESTERS", {"DROPBOX": tester}),
        sync_playwright() as playwright,
    ):
        credentials = {"app_key": "test-key", "app_secret": "test-secret", "refresh_token": "fake-refresh-grant"}
        created = client.post(
            "/api/integrations/",
            json={
                "direction": "DESTINATION",
                "integration_type": "DROPBOX",
                "name": "Archive",
                "config": {"folder": "/Inbox"},
                "credentials": credentials,
            },
        )
        assert created.status_code == 201

        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(locale="en-US")
        page.route("**/*", serve_dashboard)
        page.goto("http://localhost/integrations")
        page.locator("#cookieNoticeAccept").click()
        page.get_by_role("button", name="Edit Archive").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("button", name="Test Connection", exact=True).click()
        expect(dialog.get_by_role("status")).to_contain_text("Dropbox connection successful")
        assert tester.call_args.args[1] == credentials
        browser.close()
