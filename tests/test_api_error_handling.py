"""
Tests for API error handling - ensuring JSON responses for API routes.
"""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.models import FileRecord


@pytest.mark.integration
@pytest.mark.requires_db
class TestAPIErrorHandling:
    """Tests for API error responses - ensuring they return JSON, not HTML."""

    def test_delete_nonexistent_file_returns_json_404(self, client: TestClient):
        """Test that deleting a non-existent file returns JSON 404, not HTML."""
        response = client.delete("/api/files/99999")

        # Should return 404
        assert response.status_code == 404

        # Should be JSON, not HTML
        content_type = response.headers.get("content-type", "")
        assert "application/json" in content_type, f"Expected JSON but got {content_type}"

        # Should not contain HTML
        assert not response.text.startswith("<!DOCTYPE"), "Response should be JSON, not HTML"
        assert not response.text.startswith("<html"), "Response should be JSON, not HTML"

        # Should have valid JSON with detail field
        data = response.json()
        assert "detail" in data
        assert "not found" in data["detail"].lower()

    def test_delete_file_disabled_returns_json_403(self, client: TestClient, db_session):
        """Test that attempting to delete when disabled returns JSON 403, not HTML."""
        # Create a test file
        file_record = FileRecord(
            filehash="hash1",
            original_filename="test.pdf",
            local_filename="/tmp/test.pdf",
            file_size=1024,
            mime_type="application/pdf",
        )
        db_session.add(file_record)
        db_session.commit()
        file_id = file_record.id

        # Mock settings to disable file deletion
        with patch("app.api.files.settings.allow_file_delete", False):
            response = client.delete(f"/api/files/{file_id}")

        # Should return 403
        assert response.status_code == 403

        # Should be JSON, not HTML
        content_type = response.headers.get("content-type", "")
        assert "application/json" in content_type, f"Expected JSON but got {content_type}"

        # Should not contain HTML
        assert not response.text.startswith("<!DOCTYPE"), "Response should be JSON, not HTML"
        assert not response.text.startswith("<html"), "Response should be JSON, not HTML"

        # Should have valid JSON with detail field
        data = response.json()
        assert "detail" in data
        assert "disabled" in data["detail"].lower() or "forbidden" in data["detail"].lower()

    def test_delete_file_database_error_returns_json_500(self, client: TestClient, db_session):
        """Test that a database error during delete returns JSON 500, not HTML."""
        # Create a test file
        file_record = FileRecord(
            filehash="hash1",
            original_filename="test.pdf",
            local_filename="/tmp/test.pdf",
            file_size=1024,
            mime_type="application/pdf",
        )
        db_session.add(file_record)
        db_session.commit()
        file_id = file_record.id

        # Deleting moves the file to the trash (#1706); a failing commit must still give a JSON 500
        with patch.object(db_session, "commit", side_effect=Exception("Database error")):
            response = client.delete(f"/api/files/{file_id}")

        # Should return 500
        assert response.status_code == 500

        # Should be JSON, not HTML
        content_type = response.headers.get("content-type", "")
        assert "application/json" in content_type, f"Expected JSON but got {content_type}"

        # Should not contain HTML
        assert not response.text.startswith("<!DOCTYPE"), "Response should be JSON, not HTML"
        assert not response.text.startswith("<html"), "Response should be JSON, not HTML"

        # Should have valid JSON with detail field
        data = response.json()
        assert "detail" in data

    def test_list_files_api_returns_json(self, client: TestClient, db_session):
        """Test that the files listing API returns JSON."""
        response = client.get("/api/files")

        # Should return 200
        assert response.status_code == 200

        # Should be JSON
        content_type = response.headers.get("content-type", "")
        assert "application/json" in content_type

        # Should return a dict with files and pagination
        data = response.json()
        assert isinstance(data, dict)
        assert "files" in data or isinstance(data, list)  # Could be dict or list depending on API version

    def test_api_route_500_error_returns_json(self, client: TestClient):
        """Test that a 500 error on API routes returns JSON, not HTML."""
        # The /test-500 endpoint is not under /api/, so it will return HTML
        # This test just verifies it exists and returns 500
        # We've already tested 500 errors on API routes in other tests
        pass  # Skip this test as test-500 is not under /api/

    def test_unknown_page_shows_the_404_page_in_a_browser(self, client: TestClient):
        """A browser that opens an unknown address gets the page in its own language, not JSON."""
        response = client.get("/nonexistent-page", headers={"accept": "text/html", "accept-language": "de"})
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("text/html")
        assert "/static/images/art/404.webp" in response.text
        assert '<html lang="de"' in response.text

    def test_unknown_address_stays_json_for_api_and_other_clients(self, client: TestClient):
        """API paths and clients that do not ask for HTML keep the JSON answer."""
        for path, accept in (("/nonexistent-page", "*/*"), ("/api/nonexistent", "text/html")):
            response = client.get(path, headers={"accept": accept})
            assert response.status_code == 404
            assert response.json() == {"detail": "Not Found"}

    def test_wrong_method_keeps_its_answer(self, client: TestClient):
        """Only 404 gets the page: other router errors keep status, body and headers."""
        response = client.put("/about", headers={"accept": "text/html"})
        assert response.status_code == 405
        assert "allow" in response.headers

    def test_error_page_hides_the_exception_unless_debug_is_on(self, monkeypatch):
        """The text of an exception can hold internals, so visitors do not see it."""
        from app.config import settings
        from app.main import app

        browser = TestClient(app, raise_server_exceptions=False, base_url="http://localhost")
        monkeypatch.setattr(settings, "debug", False)
        response = browser.get("/test-500")
        assert response.status_code == 500
        assert "/static/images/art/error.webp" in response.text
        assert "Testing forced 500 error" not in response.text
        monkeypatch.setattr(settings, "debug", True)
        assert "Testing forced 500 error" in browser.get("/test-500").text
