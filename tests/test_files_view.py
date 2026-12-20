"""
Test the /files view UI endpoint to ensure template rendering works correctly.
"""

import pytest
from fastapi.testclient import TestClient

from app.models import FileRecord


def _assert_no_template_errors(content: str):
    """Helper function to check that min/max undefined errors are not present."""
    assert "'min' is undefined" not in content
    assert "'max' is undefined" not in content


@pytest.mark.integration
@pytest.mark.requires_db
class TestFilesView:
    """Tests for the /files UI view."""

    def test_files_view_renders_without_error(self, client: TestClient, db_session):
        """Test that the /files view renders without 'min' undefined error."""
        # Create some test files to ensure pagination works
        for i in range(10):
            file_record = FileRecord(
                filehash=f"hash{i}",
                original_filename=f"test{i}.pdf",
                local_filename=f"/tmp/test{i}.pdf",
                file_size=1024 * (i + 1),
                mime_type="application/pdf",
            )
            db_session.add(file_record)
        db_session.commit()

        # Access the /files view
        response = client.get("/files")
        assert response.status_code == 200

        # Check that the response is HTML
        assert "text/html" in response.headers.get("content-type", "")

        # Check that the response contains expected content
        content = response.text
        assert "File Records" in content

        # Ensure no 'min' or 'max' is undefined error - this is the key fix we're testing
        _assert_no_template_errors(content)

    def test_files_view_pagination_with_many_pages(self, client: TestClient, db_session):
        """Test that pagination works correctly with many pages and min/max functions work."""
        # Create enough files to span multiple pages (e.g., 150 files with 50 per page = 3 pages)
        for i in range(150):
            file_record = FileRecord(
                filehash=f"hash{i}",
                original_filename=f"test{i}.pdf",
                local_filename=f"/tmp/test{i}.pdf",
                file_size=1024,
                mime_type="application/pdf",
            )
            db_session.add(file_record)
        db_session.commit()

        # Access the /files view with pagination
        response = client.get("/files?page=2&per_page=50")
        assert response.status_code == 200

        content = response.text

        # The key test: ensure the min/max functions work in the template
        # (they're used for pagination on lines 397 and 406 of files.html)
        _assert_no_template_errors(content)

    def test_files_view_includes_drag_drop_elements(self, client: TestClient, db_session):
        """Test that the /files view includes drag-and-drop upload elements."""
        # Access the /files view
        response = client.get("/files")
        assert response.status_code == 200

        content = response.text

        # Check that drag-and-drop elements are present
        assert "dropOverlay" in content, "Drop overlay element should be present"
        assert "uploadModal" in content, "Upload modal element should be present"
        assert "drop-overlay" in content, "Drop overlay CSS class should be present"
        assert "upload-modal" in content, "Upload modal CSS class should be present"

        # Check that the upload.js script is included
        assert "/static/js/upload.js" in content, "upload.js script should be included"

        # Check for drag-and-drop event handlers
        assert "dragenter" in content or "drag" in content, "Drag event handlers should be present"
        assert "Drop files or folders anywhere to upload" in content, "Drop message should be present"

    def test_files_view_saved_searches_support_pinning_and_deep_links(self, client: TestClient):
        """The files view can pin saved searches and open them as URL filters."""
        response = client.get("/files")
        assert response.status_code == 200

        content = response.text
        assert "toggleSavedSearchPin" in content
        assert "files.js_pin_saved_search_aria" not in content
        assert "pinSavedSearchAria" in content
        assert "link.href = '/files?' + new URLSearchParams(s.filters || {}).toString();" in content
        # Saved-search names are user input: they are set as text, never as HTML.
        assert "link.textContent = name;" in content
        assert 'id="savedSearchesToggle"' in content
        assert 'id="saved-searches-list"' in content

    def test_files_view_has_one_search_field_and_collapsed_filters(self, client: TestClient):
        """One search field, a Filter button for the collapsed panel and a link to /search (#1411)."""
        response = client.get("/files")
        assert response.status_code == 200
        # Only the page itself: the language picker in the header has its own search box.
        content = response.text.split('<main id="main-content"', 1)[1].split("</main>", 1)[0]

        assert content.count('type="search"') == 1
        assert 'id="search" name="search"' in content
        assert 'id="fulltext-search"' not in content

        assert 'id="filterToggle" aria-expanded="false" aria-controls="filterPanel"' in content
        assert '<div id="filterPanel" hidden' in content
        for name in ("status", "mime_type", "date_from", "date_to", "storage_provider", "tags", "ocr_quality"):
            assert f'name="{name}"' in content

        assert 'href="/search" id="advancedSearchLink"' in content
        assert response.text.count('href="/search') == 1  # reachable from here, but not a menu entry
        assert 'id="activeFilters"' not in content

    def test_files_view_search_placeholder_follows_full_text_availability(self, client: TestClient):
        """Without the search index the field only promises a name search."""
        from unittest.mock import patch

        with patch("app.config.settings.enable_search", True):
            assert "Search names and content" in client.get("/files").text
        with patch("app.config.settings.enable_search", False):
            content = client.get("/files").text
        assert "Search file names" in content
        assert "Search names and content" not in content

    def test_files_view_shows_active_filters_as_removable_chips(self, client: TestClient):
        """Each active filter is a chip whose link drops only that filter."""
        from unittest.mock import patch

        with patch("app.config.settings.enable_search", False):
            response = client.get(
                "/files",
                params={"search": "tax", "status": "completed", "mime_type": "application/pdf", "sort_by": "id"},
            )
        assert response.status_code == 200
        content = response.text

        assert content.count('class="filter-chip') == 2
        assert 'data-filter="status"' in content
        assert 'data-filter="mime_type"' in content
        assert "Filed" in content
        # Removing the status keeps the search, the other filter and the sorting.
        assert 'href="/files?search=tax&amp;mime_type=application%2Fpdf&amp;sort_by=id"' in content
        assert 'href="/files?search=tax&amp;status=completed&amp;sort_by=id"' in content
        # Full-text search is off here, so there is no advanced search to carry the term to (#1616).
        assert 'id="advancedSearchLink"' not in content
        assert 'value="tax"' in content

    def test_files_view_empty_state(self, client: TestClient):
        """An empty list explains itself; with a filter it offers to reset."""
        from unittest.mock import patch

        assert "No documents yet" in client.get("/files").text
        with patch("app.config.settings.enable_search", False):
            filtered = client.get("/files", params={"search": "nothing-matches-this"}).text
        assert "No matching documents" in filtered
        assert "No documents yet" not in filtered
