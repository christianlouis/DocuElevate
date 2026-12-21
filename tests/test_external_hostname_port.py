"""EXTERNAL_HOSTNAME with a port must not lock users out with "Invalid host header"."""

from unittest.mock import patch

import pytest
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.services.sftp_credentials import connection_info
from app.utils.network import hostname_without_port


@pytest.mark.unit
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("192.168.1.30:8000", "192.168.1.30"),
        ("nas.local:8000", "nas.local"),
        ("NAS.local", "nas.local"),
        ("docuelevate.example.com", "docuelevate.example.com"),
        (" https://docuelevate.example.com:8443/path ", "docuelevate.example.com"),
        ("*.example.com", "*.example.com"),
        ("*", "*"),
        ("", ""),
        ("[broken", ""),
    ],
)
def test_hostname_without_port(value: str, expected: str) -> None:
    assert hostname_without_port(value) == expected


@pytest.mark.unit
def test_configured_host_with_port_is_accepted_and_others_are_refused() -> None:
    app = Starlette(routes=[Route("/", lambda request: PlainTextResponse("ok"))])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[hostname_without_port("192.168.1.30:8000")])
    client = TestClient(app)

    assert client.get("/", headers={"host": "192.168.1.30:8000"}).status_code == 200
    refused = client.get("/", headers={"host": "evil.example:8000"})
    assert refused.status_code == 400
    assert refused.text == "Invalid host header"


@pytest.mark.unit
def test_app_uses_the_host_without_port() -> None:
    """The real app must build its allow list through the helper."""
    from app.config import settings
    from app.main import app

    middleware = next(m for m in app.user_middleware if m.cls is TrustedHostMiddleware)
    assert (hostname_without_port(settings.external_hostname) or "localhost") in middleware.kwargs["allowed_hosts"]
    assert not any(":" in host for host in middleware.kwargs["allowed_hosts"])


@pytest.mark.unit
def test_sftp_host_has_no_web_port() -> None:
    with patch("app.services.sftp_credentials.settings") as settings:
        settings.sftp_intake_public_host = ""
        settings.public_base_url = None
        settings.external_hostname = "nas.local:8000"
        settings.sftp_intake_public_port = 2222
        assert connection_info().host == "nas.local"
