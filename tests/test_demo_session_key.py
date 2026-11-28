"""The SESSION_SECRET published in .env.demo must never be accepted as the active key."""

from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.config import PUBLICLY_KNOWN_SESSION_SECRETS, Settings

DEMO_SECRET = next(iter(PUBLICLY_KNOWN_SESSION_SECRETS))
REAL_SECRET = "a" * 64


@pytest.mark.security
class TestPublicSessionSecret:
    def test_known_public_secret_is_rejected(self):
        with pytest.raises(ValidationError, match="publicly known"):
            Settings(_env_file=None, auth_enabled=True, session_secret=DEMO_SECRET)

    def test_known_public_secret_rejected_even_with_auth_disabled(self):
        """The key also derives the credential-encryption key, so auth mode is irrelevant."""
        with pytest.raises(ValidationError, match="publicly known"):
            Settings(_env_file=None, auth_enabled=False, session_secret=DEMO_SECRET)

    def test_known_public_secret_allowed_as_previous_for_rotation(self):
        settings = Settings(
            _env_file=None,
            auth_enabled=True,
            session_secret=REAL_SECRET,
            session_secret_previous=DEMO_SECRET,
        )
        assert settings.session_secret_previous == DEMO_SECRET

    def test_env_demo_does_not_ship_a_session_secret(self):
        env_demo = Path(__file__).resolve().parents[1] / ".env.demo"
        lines = [line.strip() for line in env_demo.read_text(encoding="utf-8").splitlines()]
        active = [line for line in lines if line.startswith("SESSION_SECRET=")]
        assert active == ["SESSION_SECRET="]
        for secret in PUBLICLY_KNOWN_SESSION_SECRETS:
            assert secret not in env_demo.read_text(encoding="utf-8")

    @patch("app.utils.setup_wizard.settings")
    def test_setup_wizard_flags_public_secret(self, mock_settings):
        from app.utils.setup_wizard import is_setup_required

        mock_settings.session_secret = DEMO_SECRET
        mock_settings.admin_password = "my_real_secure_password_123"
        assert is_setup_required() is True
