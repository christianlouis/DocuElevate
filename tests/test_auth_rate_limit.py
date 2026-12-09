"""Brute-force throttling of authentication endpoints (issue #1352)."""

from unittest.mock import MagicMock

import pytest

from app.middleware import rate_limit


def _request(path: str = "/auth", ip: str = "203.0.113.7") -> MagicMock:
    """Minimal stand-in for a Starlette request."""
    request = MagicMock()
    request.url.path = path
    request.client.host = ip
    return request


@pytest.mark.unit
class TestCheckAuthRateLimit:
    """Behaviour of the shared limiter helper."""

    def test_blocks_after_limit_and_returns_retry_after(self, monkeypatch):
        """The (n+1)-th attempt in the window is refused with a positive Retry-After."""
        monkeypatch.setattr(rate_limit.settings, "rate_limiting_enabled", True)
        monkeypatch.setattr(rate_limit.settings, "rate_limit_auth", "3/minute")
        results = [rate_limit.check_auth_rate_limit(_request()) for _ in range(4)]
        assert results[:3] == [None, None, None]
        assert isinstance(results[3], int) and 1 <= results[3] <= 60

    def test_budget_is_per_ip_and_per_endpoint(self, monkeypatch):
        """One client hitting the limit on /auth does not block other IPs or other endpoints."""
        monkeypatch.setattr(rate_limit.settings, "rate_limiting_enabled", True)
        monkeypatch.setattr(rate_limit.settings, "rate_limit_auth", "1/minute")
        assert rate_limit.check_auth_rate_limit(_request()) is None
        assert rate_limit.check_auth_rate_limit(_request()) is not None
        assert rate_limit.check_auth_rate_limit(_request(ip="198.51.100.1")) is None
        assert rate_limit.check_auth_rate_limit(_request(path="/api/auth/signup")) is None

    def test_disabled_rate_limiting_allows_everything(self, monkeypatch):
        """RATE_LIMITING_ENABLED=false turns the check off."""
        monkeypatch.setattr(rate_limit.settings, "rate_limiting_enabled", False)
        monkeypatch.setattr(rate_limit.settings, "rate_limit_auth", "1/minute")
        assert all(rate_limit.check_auth_rate_limit(_request()) is None for _ in range(5))

    def test_invalid_limit_falls_back_to_default(self, monkeypatch):
        """A malformed RATE_LIMIT_AUTH still enforces the 10/minute default."""
        monkeypatch.setattr(rate_limit.settings, "rate_limiting_enabled", True)
        monkeypatch.setattr(rate_limit.settings, "rate_limit_auth", "lots")
        results = [rate_limit.check_auth_rate_limit(_request()) for _ in range(11)]
        assert results[:10] == [None] * 10
        assert results[10] is not None

    def test_backend_failure_fails_open(self, monkeypatch):
        """A Redis outage must not lock users out of login."""
        monkeypatch.setattr(rate_limit.settings, "rate_limiting_enabled", True)
        broken = MagicMock()
        broken.hit.side_effect = ConnectionError("redis down")
        monkeypatch.setattr(rate_limit, "_auth_limiter", broken)
        assert rate_limit.check_auth_rate_limit(_request()) is None


@pytest.mark.integration
class TestAuthEndpointsAreThrottled:
    """The limiter is wired into the public auth routes."""

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/api/auth/signup", {"email": "a@example.com", "username": "abc", "password": "Secret-pass-123"}),
            ("/api/auth/request-password-reset", {"email": "a@example.com"}),
            ("/api/auth/reset-password", {"token": "x", "new_password": "Secret-pass-123"}),
            ("/api/auth/forgot-username", {"email": "a@example.com"}),
            ("/api/auth/resend-verification", {"email": "a@example.com"}),
            ("/api/qr-auth/claim", {"challenge_token": "x", "device_name": "phone"}),
        ],
    )
    def test_endpoint_returns_429_over_limit(self, client, monkeypatch, path, body):
        """After RATE_LIMIT_AUTH attempts the endpoint answers 429 with Retry-After."""
        monkeypatch.setattr(rate_limit.settings, "rate_limiting_enabled", True)
        monkeypatch.setattr(rate_limit.settings, "rate_limit_auth", "2/minute")
        first = [client.post(path, json=body).status_code for _ in range(2)]
        blocked = client.post(path, json=body)
        assert 429 not in first
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1

    @pytest.mark.asyncio
    async def test_local_login_redirects_with_error_when_throttled(self, monkeypatch):
        """POST /auth sends the browser back to the login page instead of checking the password."""
        from app import auth as auth_module

        monkeypatch.setattr(auth_module, "check_auth_rate_limit", lambda _request: 30)
        request = MagicMock()
        request.form.side_effect = AssertionError("form must not be read when throttled")
        response = await auth_module.auth(request, db=MagicMock())
        assert response.status_code == 302
        assert response.headers["location"].startswith("/login?error=Too+many+login+attempts")
