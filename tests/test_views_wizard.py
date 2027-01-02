"""Tests for app/views/wizard.py module."""

import re
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.models import FileRecord, UserProfile


@pytest.mark.integration
class TestWizardViews:
    """Tests for wizard view routes."""

    def test_setup_wizard_step_1(self, client):
        """Test setup wizard first step."""
        response = client.get("/setup?step=1")
        assert response.status_code == 200
        assert 'name="csrf_token"' in response.text

    def test_setup_wizard_step_2(self, client):
        """Test setup wizard second step."""
        response = client.get("/setup?step=2")
        assert response.status_code == 200

    def test_setup_wizard_step_3(self, client):
        """Test setup wizard third step."""
        response = client.get("/setup?step=3")
        assert response.status_code == 200
        api_key_input = re.search(r'<input[^>]+name="openai_api_key"[^>]*>', response.text, re.DOTALL)
        api_key_label = re.search(r'<label[^>]+for="openai_api_key"[^>]*>.*?</label>', response.text, re.DOTALL)
        assert api_key_input is not None
        assert api_key_label is not None
        assert "required" not in api_key_input.group(0)
        assert "text-red-600" not in api_key_label.group(0)
        assert "configure AI later" in response.text

    def test_setup_wizard_invalid_step(self, client):
        """Test setup wizard with invalid step number."""
        response = client.get("/setup?step=0")
        assert response.status_code == 200

    def test_setup_wizard_high_step(self, client):
        """Test setup wizard with step higher than max."""
        response = client.get("/setup?step=999")
        assert response.status_code == 200

    def test_setup_wizard_skip(self, client):
        """Test skipping the setup wizard."""
        response = client.post("/setup/skip", follow_redirects=False)
        assert response.status_code in (200, 303)

    @patch("app.utils.settings_service.get_setting_from_db")
    def test_setup_wizard_step_with_db_value(self, mock_get_setting, client):
        """Test GET /setup when settings have a stored DB value (covers lines 56-57)."""
        mock_get_setting.return_value = "stored_db_value"
        response = client.get("/setup?step=1")
        assert response.status_code == 200


@pytest.mark.integration
class TestWizardViewsPost:
    """Tests for wizard view POST routes."""

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_save_valid_data(self, mock_save, client):
        """Test saving valid wizard settings."""
        mock_save.return_value = True

        response = client.post(
            "/setup",
            data={
                "step": "1",
                "database_url": "sqlite:///test.db",
                "redis_url": "redis://localhost:6379/0",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert "/setup?step=2" in response.headers["location"]
        # At least one save should have been called
        assert mock_save.call_count >= 1

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_save_empty_values_skipped(self, mock_save, client):
        """Test that empty values are skipped during save."""
        mock_save.return_value = True

        response = client.post(
            "/setup",
            data={
                "step": "1",
                "openai_api_key": "",  # Empty value should be skipped
                "azure_endpoint": "   ",  # Whitespace only should be skipped
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        # Should not have called save for empty values
        assert mock_save.call_count == 0

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_does_not_persist_session_secret(self, mock_save, client):
        """Bootstrap secrets stay in the deployment environment, not the DB."""
        mock_save.return_value = True

        response = client.post(
            "/setup",
            data={
                "step": "2",  # session_secret is in step 2
                "session_secret": "auto-generate",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        mock_save.assert_not_called()

    @patch("app.views.wizard.get_missing_required_settings", return_value=[])
    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_save_last_step_records_completion(self, mock_save, _mock_missing, client):
        """Test that last step redirects to home."""
        mock_save.return_value = True

        # Step 3 is typically the last step
        response = client.post(
            "/setup",
            data={
                "step": "3",
                "some_setting": "value",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert any(call.args[1] == "_setup_wizard_completed" for call in mock_save.call_args_list)

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_save_failed_setting(self, mock_save, client):
        """Test handling when save_setting_to_db returns False."""
        mock_save.return_value = False

        response = client.post(
            "/setup",
            data={
                "step": "1",
                "some_key": "some_value",
            },
            follow_redirects=False,
        )

        # Should still continue even if save fails
        assert response.status_code == 303

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_does_not_persist_database_url(self, mock_save, client):
        """The DB URL is a bootstrap setting and cannot be stored inside itself."""
        mock_save.return_value = False

        response = client.post(
            "/setup",
            data={
                "step": "1",
                "database_url": "sqlite:///test.db",
            },
            follow_redirects=False,
        )

        # The wizard still proceeds, but never copies the bootstrap value to DB.
        assert response.status_code == 303
        assert "/setup?step=2" in response.headers["location"]
        mock_save.assert_not_called()

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_save_exception_handling(self, mock_save, client):
        """Test exception handling in setup_wizard_save."""
        mock_save.side_effect = Exception("Database error")

        response = client.post(
            "/setup",
            data={
                "step": "3",
                "openai_model": "gpt-4o-mini",
            },
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert "error=save_failed" in response.headers["location"]
        assert "step=3" in response.headers["location"]


@pytest.mark.integration
class TestWizardSkip:
    """Tests for wizard skip functionality."""

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_skip_success(self, mock_save, client):
        """Test successful skipping of setup wizard."""
        mock_save.return_value = True

        response = client.post("/setup/skip", follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/"
        mock_save.assert_called_once()
        call_args = mock_save.call_args[0]
        assert call_args[1] == "_setup_wizard_skipped"
        assert call_args[2] == "true"

    @patch("app.views.wizard.save_setting_to_db")
    def test_setup_wizard_skip_exception_handling(self, mock_save, client):
        """Test exception handling when skipping wizard."""
        mock_save.side_effect = Exception("Database error")

        response = client.post("/setup/skip", follow_redirects=False)

        # Should still redirect to home even on error
        assert response.status_code == 303
        assert response.headers["location"] == "/"


@pytest.mark.integration
class TestWizardUndoSkip:
    """Tests for wizard undo-skip functionality."""

    @patch("app.utils.settings_service.delete_setting_from_db")
    def test_setup_wizard_undo_skip_success(self, mock_delete, client):
        """Test successful undo of wizard skip (covers lines 166-171)."""
        mock_delete.return_value = True

        response = client.post("/setup/undo-skip", follow_redirects=False)

        assert response.status_code == 303
        assert "/setup?step=1" in response.headers["location"]
        mock_delete.assert_called_once()
        call_args = mock_delete.call_args[0]
        assert call_args[1] == "_setup_wizard_skipped"

    @patch("app.utils.settings_service.delete_setting_from_db")
    def test_setup_wizard_undo_skip_exception_handling(self, mock_delete, client):
        """Test exception handling when undoing wizard skip (covers lines 172-174)."""
        mock_delete.side_effect = Exception("Database error")

        response = client.post("/setup/undo-skip", follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/admin/settings"


@pytest.mark.integration
class TestWizardBootstrapBoundary:
    """First-run setup is public once, then administrator-only."""

    def test_real_first_run_session_can_continue_after_step_one(self, client):
        with (
            patch("app.views.wizard.app_settings.auth_enabled", True),
            patch("app.views.wizard.is_setup_required", return_value=True),
        ):
            assert client.get("/setup?step=1", follow_redirects=False).status_code == 200
            assert client.get("/setup?step=2", follow_redirects=False).status_code == 200

    @pytest.mark.parametrize("used_by", ["profile", "trashed document"])
    def test_setup_closes_for_good_once_the_installation_is_in_use(self, client, db_session, used_by):
        with (
            patch("app.views.wizard.app_settings.auth_enabled", True),
            patch("app.views.wizard.is_setup_required", return_value=True),
            patch("app.views.wizard.save_setting_to_db") as save,
        ):
            assert client.get("/setup?step=1", follow_redirects=False).status_code == 200
            if used_by == "profile":
                db_session.add(UserProfile(user_id="alice"))
            else:
                db_session.add(
                    FileRecord(filehash="x", local_filename="x.pdf", file_size=1, deleted_at=datetime.now(timezone.utc))
                )
            db_session.commit()
            # Also for the browser that began the setup before.
            responses = [
                client.post("/setup", data={"step": "2", "admin_password": "x" * 20}, follow_redirects=False),
                client.get("/setup?step=1", follow_redirects=False),
            ]
        assert [response.headers["location"].startswith("/login") for response in responses] == [True, True]
        save.assert_not_called()

    def test_setup_never_shows_a_stored_secret(self, client):
        with (
            patch("app.views.wizard.app_settings.auth_enabled", True),
            patch("app.views.wizard.app_settings.openai_api_key", "sk-stored-secret"),
            patch("app.views.wizard.is_setup_required", return_value=True),
        ):
            assert client.get("/setup?step=1", follow_redirects=False).status_code == 200
            response = client.get("/setup?step=3", follow_redirects=False)
        assert response.status_code == 200
        assert "sk-stored-secret" not in response.text
        assert "••••••••" in response.text

    def test_non_bootstrap_visitor_cannot_jump_into_setup(self, client):
        with patch("app.views.wizard.app_settings.auth_enabled", True):
            response = client.get("/setup?step=2", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login?next=/setup")

    def test_completed_install_requires_admin_for_setup(self, client):
        with (
            patch("app.views.wizard.app_settings.auth_enabled", True),
            patch("app.views.wizard.is_setup_required", return_value=False),
        ):
            response = client.get("/setup?step=1", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login?next=/setup")

    @patch("app.views.wizard.save_setting_to_db")
    def test_unauthenticated_visitor_cannot_skip_setup(self, mock_save, client):
        with patch("app.views.wizard.app_settings.auth_enabled", True):
            response = client.post("/setup/skip", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login?next=/setup/skip")
        mock_save.assert_not_called()

    def test_required_admin_password_cannot_be_skipped(self, client):
        with (
            patch("app.views.wizard.app_settings.admin_password", None),
            patch("app.views.wizard.get_setting_from_db", return_value=None),
        ):
            response = client.post(
                "/setup",
                data={"step": "2", "admin_username": "admin", "admin_password": ""},
                follow_redirects=False,
            )
        assert response.status_code == 303
        assert response.headers["location"] == "/setup?step=2&error=required_missing"
