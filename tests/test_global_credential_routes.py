"""Routes that use the operator's global credentials or raw work-directory paths are for administrators only."""

import logging
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings

ADMIN_ROUTES = [
    ("GET", "/dropbox-setup"),
    ("GET", "/google-drive-setup"),
    ("GET", "/api/azure/test"),
    ("GET", "/api/openai/test"),
    ("GET", "/api/ai/test"),
    ("POST", "/api/ai/test-extraction"),
    ("GET", "/api/google-drive/test-token"),
    ("GET", "/api/google-drive/get-token-info"),
    ("GET", "/api/dropbox/test-token"),
    ("POST", "/api/dropbox/auth-start"),
    ("GET", "/api/onedrive/test-token"),
    ("POST", "/api/diagnostic/test-notification"),
    ("GET", "/api/diagnostic/test-uptime-kuma"),
    ("POST", "/api/process/?file_path=a.pdf"),
    ("POST", "/api/processall"),
    ("POST", "/api/send_to_dropbox/?file_path=a.pdf"),
    ("POST", "/api/send_to_paperless/?file_path=a.pdf"),
    ("POST", "/api/send_to_nextcloud/?file_path=a.pdf"),
    ("POST", "/api/send_to_google_drive/?file_path=a.pdf"),
    ("POST", "/api/send_to_onedrive/?file_path=a.pdf"),
    ("POST", "/api/send_to_all_destinations/?file_path=a.pdf"),
]


@pytest.mark.security
@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_normal_account_is_rejected(client, monkeypatch, method, path):
    """A signed-in account without admin rights gets 403, not the operator's data."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "dropbox_app_secret", "global-app-secret")
    with patch("app.auth.get_current_user", return_value={"id": "u2", "sub": "u2", "is_admin": False}):
        response = client.request(method, path, json={"text": "x"} if method == "POST" else None)
    assert response.status_code == 403
    assert "global-app-secret" not in response.text


@pytest.mark.security
def test_admin_can_open_the_global_dropbox_page(client, monkeypatch):
    """The guard lets an administrator through."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    with patch("app.auth.get_current_user", return_value={"id": "a", "sub": "a", "is_admin": True}):
        assert client.get("/dropbox-setup").status_code == 200


@pytest.mark.security
def test_install_without_accounts_keeps_working(client):
    """With AUTH_ENABLED=false there is one trusted user and no admin flag."""
    assert client.get("/dropbox-setup").status_code == 200


@pytest.mark.security
def test_pdfjs_is_local_and_does_not_eval():
    """PDF.js comes from our host and never compiles code from a PDF font (CVE-2024-4367)."""
    root = Path(__file__).parent.parent / "frontend"
    calls = []
    for template in (root / "templates").rglob("*.html"):
        text = template.read_text(encoding="utf-8")
        assert "cdnjs.cloudflare.com/ajax/libs/pdf.js" not in text, template.name
        calls += re.findall(r"pdfjsLib\.getDocument\(([^\n]*)", text)
    assert len(calls) == 3
    assert all("isEvalSupported: false" in call for call in calls)
    assert (root / "static/vendor/pdfjs/3.11.174/pdf.worker.min.js").is_file()


@pytest.mark.security
def test_health_check_hides_connection_details(client, caplog):
    """The connection error goes to the log, not into the response."""
    with (
        caplog.at_level(logging.WARNING),
        patch("app.api.diagnostic.redis_lib.from_url", side_effect=OSError("host-x")),
    ):
        response = client.get("/api/diagnostic/health")
    assert "host-x" not in response.text
    assert "host-x" in caplog.text


@pytest.mark.security
def test_error_text_is_escaped_on_the_document_page():
    """Server and network error text is untrusted and must not reach innerHTML unescaped."""
    template = Path(__file__).parent.parent / "frontend" / "templates" / "file_detail.html"
    text = template.read_text(encoding="utf-8")
    assert not re.findall(r"\$\{(?:data\.detail|error\.message)", text)
    assert text.count("window.escapeHtml(data.detail") == 2
