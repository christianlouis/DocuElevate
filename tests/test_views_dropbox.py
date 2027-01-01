"""Tests for app/views/dropbox.py module."""

import json
import re
from unittest.mock import patch

import pytest

from app.models import UserIntegration


@pytest.mark.integration
class TestDropboxViews:
    """Tests for Dropbox view routes."""

    def test_dropbox_setup_page(self, client):
        """Test the Dropbox setup page."""
        response = client.get("/dropbox-setup")
        assert response.status_code == 200

    def test_dropbox_callback_no_code(self, client):
        """Test the Dropbox OAuth callback without code."""
        response = client.get("/dropbox-callback", follow_redirects=False)
        assert response.status_code == 200

    def test_dropbox_callback_with_error(self, client):
        """Test the Dropbox OAuth callback with error."""
        response = client.get("/dropbox-callback?error=access_denied")
        assert response.status_code == 200

    def test_dropbox_callback_with_code(self, client):
        """Test the Dropbox OAuth callback with auth code."""
        response = client.get("/dropbox-callback?code=test_code")
        assert response.status_code == 200
        body = response.text
        # The next page never gets a token (#1040). Without a personal connection it is the operator's page.
        assert 'window.location.replace("/admin/status")' in body
        assert "access_token" not in body

    def test_dropbox_watch_folder_path_is_optional_before_oauth(self, client):
        response = client.get("/integrations")
        assert response.status_code == 200
        tag = re.search(r'<input id="wf-dbx-folder"[^>]+>', response.text)
        assert tag is not None
        assert " required" not in tag.group(0)
        assert 'aria-required="true"' not in tag.group(0)
        assert "You can leave this empty and choose the folder after signing in." in response.text
        assert 'id="wf-dbx-token-budget"' in response.text
        assert "Normal uploads and later changes are not affected." in response.text
        assert "DEFAULT_BACKFILL_TOKEN_BUDGET" in response.text

    def test_dropbox_setup_page_with_unknown_integration_id(self, client):
        """An id that is not the caller's never reaches the script; the page then sets up the global connection."""
        response = client.get("/dropbox-setup?integration_id=42")
        assert response.status_code == 200
        assert "const integrationId = null;" in response.text

    def test_dropbox_setup_page_without_integration_id(self, client):
        """Without integration_id the page sets up the global connection."""
        response = client.get("/dropbox-setup")
        assert response.status_code == 200
        assert "const integrationId = null;" in response.text

    def test_dropbox_setup_user_mode_invalid_json_config(self, client, db_session):
        """Test user-mode renders correctly when integration.config is invalid JSON."""
        owner_id = "user_invalid_json@example.com"
        integration = UserIntegration(
            owner_id=owner_id,
            direction="DESTINATION",
            integration_type="DROPBOX",
            name="My Dropbox (bad cfg)",
            config="{INVALID JSON}",
            is_active=True,
        )
        db_session.add(integration)
        db_session.commit()
        db_session.refresh(integration)

        with patch("app.views.dropbox.get_current_owner_id", return_value=owner_id):
            response = client.get(f"/dropbox-setup?integration_id={integration.id}")

        assert response.status_code == 200
        # Should render user mode without errors despite the bad config
        assert b"user_mode" not in response.content or b"Back to Integrations" in response.content

    def test_dropbox_setup_user_mode_none_config(self, client, db_session):
        """Test user-mode renders correctly when integration.config is None (no folder path)."""
        owner_id = "user_none_cfg@example.com"
        integration = UserIntegration(
            owner_id=owner_id,
            direction="DESTINATION",
            integration_type="DROPBOX",
            name="My Dropbox (no cfg)",
            config=None,
            is_active=True,
        )
        db_session.add(integration)
        db_session.commit()
        db_session.refresh(integration)

        with patch("app.views.dropbox.get_current_owner_id", return_value=owner_id):
            response = client.get(f"/dropbox-setup?integration_id={integration.id}")

        assert response.status_code == 200
        # Should render user mode without errors, with empty folder_path
        assert b"Back to Integrations" in response.content

    def test_dropbox_setup_user_mode_watchfolder_config(self, client, db_session):
        """Test user-mode correctly loads folder_path from WATCH_FOLDER source config."""
        owner_id = "user_wf_cfg@example.com"
        integration = UserIntegration(
            owner_id=owner_id,
            direction="SOURCE",
            integration_type="WATCH_FOLDER",
            name="My Dropbox Watch",
            config=json.dumps({"source_type": "dropbox", "folder_path": "/Inbox"}),
            is_active=True,
        )
        db_session.add(integration)
        db_session.commit()
        db_session.refresh(integration)

        with patch("app.views.dropbox.get_current_owner_id", return_value=owner_id):
            response = client.get(f"/dropbox-setup?integration_id={integration.id}")

        assert response.status_code == 200
        assert b"/Inbox" in response.content
        assert b"Back to Integrations" in response.content

    def test_dropbox_setup_user_mode_integration_not_found(self, client, db_session):
        """Test user-mode falls back to admin mode when integration not owned by user."""
        with patch("app.views.dropbox.get_current_owner_id", return_value="other_user@example.com"):
            response = client.get("/dropbox-setup?integration_id=999999")

        assert response.status_code == 200
        # Falls back to admin mode (no "Back to Integrations" link)
        assert b"Set up the Dropbox integration" in response.content
        """Test user-mode correctly loads folder path from integration config."""
        owner_id = "user_valid_cfg@example.com"
        integration = UserIntegration(
            owner_id=owner_id,
            direction="DESTINATION",
            integration_type="DROPBOX",
            name="My Dropbox",
            config=json.dumps({"folder": "/Documents/Uploads"}),
            is_active=True,
        )
        db_session.add(integration)
        db_session.commit()
        db_session.refresh(integration)

        with patch("app.views.dropbox.get_current_owner_id", return_value=owner_id):
            response = client.get(f"/dropbox-setup?integration_id={integration.id}")

        assert response.status_code == 200
        assert b"/Documents/Uploads" in response.content
        assert b"Back to Integrations" in response.content


@pytest.mark.integration
class TestDropboxCallbackUrl:
    """Tests that the callback_url is correctly passed to templates."""

    def test_setup_page_includes_callback_url(self, client):
        """Setup page should include the callback_url variable in its response."""
        response = client.get("/dropbox-setup")
        assert response.status_code == 200
        assert b"/dropbox-callback" in response.content

    def test_setup_page_uses_public_base_url_when_set(self, client):
        """When PUBLIC_BASE_URL is configured, it should appear in the redirect URI hint."""
        with patch("app.views.dropbox.settings") as mock_settings:
            mock_settings.public_base_url = "https://configured.example.com"
            mock_settings.dropbox_app_key = ""
            mock_settings.dropbox_app_secret = ""
            mock_settings.dropbox_refresh_token = ""
            mock_settings.dropbox_folder = ""
            mock_settings.dropbox_allow_global_credentials_for_integrations = False
            response = client.get("/dropbox-setup")
        assert response.status_code == 200
        # The configured public_base_url hostname must appear in the page (redirect URI display)
        page_text = response.text
        assert "configured.example.com/dropbox-callback" in page_text
