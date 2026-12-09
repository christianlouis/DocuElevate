"""Regression tests: admin guards must honour server-side session revocation.

Admin dependencies used to read ``request.session["user"]`` directly, so a
signed cookie kept admin access after its server-side session was revoked (or
when the cookie was forged with a known ``SESSION_SECRET``).  Every admin guard
now resolves the user through :func:`app.auth.get_current_user`.
"""

import importlib
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

ADMIN_USER = {"id": "admin", "email": "admin@example.com", "is_admin": True}

#: (module, guard name) for API guards that raise HTTP 403.
API_GUARDS = [
    ("app.api.admin_users", "_require_admin"),
    ("app.api.backup", "_require_admin"),
    ("app.api.billing", "_require_admin"),
    ("app.api.compliance", "_require_admin"),
    ("app.api.database", "_require_admin"),
    ("app.api.plans", "_require_admin"),
    ("app.api.scheduled_jobs", "_require_admin"),
    ("app.api.settings", "require_admin"),
    ("app.api.system_reset", "_require_admin"),
    ("app.api.webhooks", "_require_admin"),
]

#: View guards return ``None`` instead of raising.
VIEW_GUARDS = [
    ("app.views.admin_users", "_require_admin"),
    ("app.views.compliance", "_require_admin"),
    ("app.views.scheduled_jobs", "_require_admin"),
    ("app.views.status", "_require_admin"),
]


def _guard(module_name: str, attr: str):
    return getattr(importlib.import_module(module_name), attr)


def _cookie_only_admin_request(session_token: str | None = None) -> MagicMock:
    """A request whose signed cookie claims admin rights."""
    request = MagicMock()
    request.state = MagicMock(spec=[])  # no api_token_user
    request.session = {"user": dict(ADMIN_USER)}
    if session_token:
        request.session["_session_token"] = session_token
    request.scope = {"type": "http", "path": "/api/settings/credentials"}
    request.method = "GET"
    return request


@pytest.fixture
def auth_enabled():
    with patch("app.auth.settings.auth_enabled", True):
        yield


@pytest.mark.security
@pytest.mark.usefixtures("auth_enabled")
class TestApiAdminGuards:
    @pytest.mark.parametrize(("module_name", "attr"), API_GUARDS)
    def test_cookie_without_server_session_is_rejected(self, module_name, attr):
        """A forged or untracked cookie with is_admin=True must not pass."""
        with pytest.raises(HTTPException) as exc_info:
            _guard(module_name, attr)(_cookie_only_admin_request())
        assert exc_info.value.status_code == 403

    @pytest.mark.parametrize(("module_name", "attr"), API_GUARDS)
    def test_revoked_server_session_is_rejected(self, module_name, attr):
        """A cookie whose server-side session was revoked must not pass."""
        with patch("app.utils.session_manager.validate_session", return_value=None):
            with pytest.raises(HTTPException) as exc_info:
                _guard(module_name, attr)(_cookie_only_admin_request(session_token="revoked-token"))
        assert exc_info.value.status_code == 403

    @pytest.mark.parametrize(("module_name", "attr"), API_GUARDS)
    def test_valid_admin_passes(self, module_name, attr):
        with patch("app.auth.get_current_user", return_value=dict(ADMIN_USER)):
            _guard(module_name, attr)(MagicMock())

    @pytest.mark.parametrize(("module_name", "attr"), API_GUARDS)
    def test_non_admin_is_rejected(self, module_name, attr):
        with patch("app.auth.get_current_user", return_value={"id": "u1", "is_admin": False}):
            with pytest.raises(HTTPException) as exc_info:
                _guard(module_name, attr)(MagicMock())
        assert exc_info.value.status_code == 403


@pytest.mark.security
@pytest.mark.usefixtures("auth_enabled")
class TestViewAdminGuards:
    @pytest.mark.parametrize(("module_name", "attr"), VIEW_GUARDS)
    def test_cookie_without_server_session_is_rejected(self, module_name, attr):
        assert _guard(module_name, attr)(_cookie_only_admin_request()) is None

    @pytest.mark.parametrize(("module_name", "attr"), VIEW_GUARDS)
    def test_revoked_server_session_is_rejected(self, module_name, attr):
        with patch("app.utils.session_manager.validate_session", return_value=None):
            assert _guard(module_name, attr)(_cookie_only_admin_request(session_token="revoked-token")) is None

    @pytest.mark.parametrize(("module_name", "attr"), VIEW_GUARDS)
    def test_valid_admin_passes(self, module_name, attr):
        with patch("app.auth.get_current_user", return_value=dict(ADMIN_USER)):
            assert _guard(module_name, attr)(MagicMock()) == ADMIN_USER


@pytest.mark.security
@pytest.mark.usefixtures("auth_enabled")
class TestSettingsViewDecorator:
    @pytest.mark.asyncio
    async def test_cookie_without_server_session_redirects(self):
        from app.views.settings import require_admin_access

        called = False

        @require_admin_access
        async def handler(request):
            nonlocal called
            called = True

        response = await handler(_cookie_only_admin_request())
        assert called is False
        assert response.status_code == 302


@pytest.mark.security
class TestCentralHelpers:
    def test_get_admin_user_returns_none_for_non_dict(self):
        from app.auth import get_admin_user

        with patch("app.auth.get_current_user", return_value=None):
            assert get_admin_user(MagicMock()) is None

    def test_require_admin_returns_user(self):
        from app.auth import require_admin

        with patch("app.auth.get_current_user", return_value=dict(ADMIN_USER)):
            assert require_admin(MagicMock()) == ADMIN_USER
