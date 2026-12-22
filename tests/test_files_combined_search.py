"""Tests for the single search field of the documents page (#1411).

The field matches the file name and, when the full-text index is available,
the indexed text. Owner scoping stays in the database query.
"""

from unittest.mock import MagicMock, patch

import pytest

from app.models import FileRecord
from app.utils.file_queries import FULLTEXT_MATCH_LIMIT, apply_search_filter, fulltext_match_ids
from app.utils.tribe_scope import ensure_document_scope

SEARCH = "app.utils.file_queries.search_documents"


def _file(db_session, name: str, owner_id: str | None = None, is_private: bool = False) -> FileRecord:
    scope = ensure_document_scope(db_session, owner_id) if owner_id else (None, None)
    record = FileRecord(
        owner_id=owner_id,
        filehash=f"hash-{name}",
        original_filename=name,
        local_filename=f"/tmp/{name}",
        file_size=2048,
        mime_type="application/pdf",
        is_private=is_private,
        tenant_id=scope[0],
        tribe_id=scope[1],
    )
    db_session.add(record)
    db_session.commit()
    db_session.refresh(record)
    return record


def _hits(*records: FileRecord) -> dict:
    return {"results": [{"file_id": r.id} for r in records], "total": len(records)}


def _names(query) -> set[str]:
    return {r.original_filename for r in query.all()}


@pytest.mark.unit
class TestApplySearchFilter:
    """The shared query helper."""

    def test_empty_search_leaves_query_unchanged(self, db_session):
        _file(db_session, "a.pdf")
        query = db_session.query(FileRecord)
        with patch(SEARCH) as search:
            assert apply_search_filter(query, db_session, MagicMock(), "   ") is query
        search.assert_not_called()

    def test_matches_name_or_full_text(self, db_session):
        by_name = _file(db_session, "invoice-march.pdf")
        by_text = _file(db_session, "scan-0042.pdf")
        _file(db_session, "holiday.pdf")

        with (
            patch("app.utils.file_queries.settings.enable_search", True),
            patch(SEARCH, return_value=_hits(by_text)) as search,
        ):
            query = apply_search_filter(db_session.query(FileRecord), db_session, MagicMock(), " invoice ")
            assert _names(query) == {by_name.original_filename, by_text.original_filename}

        assert search.call_args.args == ("invoice",)
        assert search.call_args.kwargs["matching_strategy"] == "all"
        assert search.call_args.kwargs["per_page"] == FULLTEXT_MATCH_LIMIT
        assert search.call_args.kwargs["timeout"] > 0

    def test_name_only_when_full_text_is_disabled(self, db_session):
        _file(db_session, "invoice-march.pdf")
        _file(db_session, "scan-0042.pdf")

        with patch("app.utils.file_queries.settings.enable_search", False), patch(SEARCH) as search:
            query = apply_search_filter(db_session.query(FileRecord), db_session, MagicMock(), "invoice")
            assert _names(query) == {"invoice-march.pdf"}
        search.assert_not_called()

    def test_database_searches_recognised_text_when_full_text_is_disabled(self, db_session):
        """The one-container install has no index: every word must occur in name, title or text."""
        scan = _file(db_session, "scan-0042.pdf")
        scan.ocr_text = "Stadtwerke Hamburg\nIhre Stromlieferung, 100% Ökostrom"
        scan.document_title = "Rechnung Dezember"
        other = _file(db_session, "scan-0043.pdf")
        other.ocr_text = "Stadtwerke Kiel, 1000 Liter"
        db_session.commit()

        def found(term: str) -> set[str]:
            return _names(apply_search_filter(db_session.query(FileRecord), db_session, MagicMock(), term))

        with patch("app.utils.file_queries.settings.enable_search", False):
            assert found("stromlieferung") == {"scan-0042.pdf"}
            assert found("rechnung stadtwerke") == {"scan-0042.pdf"}
            assert found("ökostrom") == {"scan-0042.pdf"}
            assert found("100%") == {"scan-0042.pdf"}
            assert found("stadtwerke") == {"scan-0042.pdf", "scan-0043.pdf"}
            assert found("stadtwerke gaslieferung") == set()

    def test_database_search_keeps_the_scope_of_the_query(self, db_session):
        for owner in ("alice", "bob"):
            _file(db_session, f"{owner}.pdf", owner_id=owner).ocr_text = "Stromlieferung"
        db_session.commit()
        query = db_session.query(FileRecord).filter(FileRecord.owner_id == "alice")
        with patch("app.utils.file_queries.settings.enable_search", False):
            assert _names(apply_search_filter(query, db_session, MagicMock(), "stromlieferung")) == {"alice.pdf"}

    def test_name_only_when_full_text_fails(self, db_session):
        _file(db_session, "invoice-march.pdf")
        _file(db_session, "scan-0042.pdf")

        with (
            patch("app.utils.file_queries.settings.enable_search", True),
            patch(SEARCH, side_effect=RuntimeError("index down")),
        ):
            query = apply_search_filter(db_session.query(FileRecord), db_session, MagicMock(), "invoice")
            assert _names(query) == {"invoice-march.pdf"}

    def test_name_only_when_meilisearch_is_not_reachable(self, db_session):
        """Without a client ``search_documents`` returns no hits; the name still matches."""
        _file(db_session, "invoice-march.pdf")
        _file(db_session, "scan-0042.pdf")

        with (
            patch("app.utils.file_queries.settings.enable_search", True),
            patch("app.utils.meilisearch_client.get_meilisearch_client", return_value=None) as get_client,
        ):
            query = apply_search_filter(db_session.query(FileRecord), db_session, MagicMock(), "invoice")
            assert _names(query) == {"invoice-march.pdf"}
        assert get_client.call_args.kwargs["timeout"] > 0

    def test_malformed_hits_are_ignored(self, db_session):
        record = _file(db_session, "scan.pdf")
        result = {"results": [{"file_id": "x"}, {}, {"file_id": str(record.id)}]}
        with patch("app.utils.file_queries.settings.enable_search", True), patch(SEARCH, return_value=result):
            assert fulltext_match_ids(db_session, MagicMock(), "scan") == [record.id]

    def test_one_letter_does_not_query_the_index(self, db_session):
        with patch("app.utils.file_queries.settings.enable_search", True), patch(SEARCH) as search:
            assert fulltext_match_ids(db_session, MagicMock(), "a") == []
        search.assert_not_called()


@pytest.mark.integration
@pytest.mark.requires_db
class TestFilesPageSearch:
    """GET /files?search=... through the view."""

    def test_page_lists_name_and_full_text_matches(self, client, db_session):
        _file(db_session, "invoice-march.pdf")
        by_text = _file(db_session, "scan-0042.pdf")
        _file(db_session, "holiday.pdf")

        with patch("app.utils.file_queries.settings.enable_search", True), patch(SEARCH, return_value=_hits(by_text)):
            response = client.get("/files", params={"search": "invoice"})

        assert response.status_code == 200
        assert "invoice-march.pdf" in response.text
        assert "scan-0042.pdf" in response.text
        assert "holiday.pdf" not in response.text
        assert 'id="advancedSearchLink"' in response.text

    def test_page_filters_by_name_without_full_text(self, client, db_session):
        _file(db_session, "invoice-march.pdf")
        _file(db_session, "scan-0042.pdf")

        with patch("app.utils.file_queries.settings.enable_search", False), patch(SEARCH) as search:
            response = client.get("/files", params={"search": "invoice"})
            bookmark = client.get("/search", params={"q": "invoice & tax"}, follow_redirects=False)

        assert bookmark.headers["location"] == "/files?search=invoice+%26+tax"
        assert response.status_code == 200
        assert 'id="advancedSearchLink"' not in response.text
        search.assert_not_called()
        assert "invoice-march.pdf" in response.text
        assert "scan-0042.pdf" not in response.text

    def test_search_combines_with_other_filters(self, client, db_session):
        pdf = _file(db_session, "scan-pdf.pdf")
        image = _file(db_session, "scan-image.png")
        image.mime_type = "image/png"
        db_session.commit()

        with (
            patch("app.utils.file_queries.settings.enable_search", True),
            patch(SEARCH, return_value=_hits(pdf, image)),
        ):
            response = client.get("/files", params={"search": "contract", "mime_type": "image/png"})

        assert "scan-image.png" in response.text
        assert "scan-pdf.pdf" not in response.text

    def test_full_text_hits_stay_inside_owner_scope(self, client, db_session):
        """A hit for another user's document never reaches the list."""
        mine = _file(db_session, "mine-scan.pdf", owner_id="alice")
        mine_by_name = _file(db_session, "contract-alice.pdf", owner_id="alice")
        theirs = _file(db_session, "theirs-scan.pdf", owner_id="bob")
        theirs_by_name = _file(db_session, "contract-bob.pdf", owner_id="bob")

        with (
            patch("app.utils.user_scope.settings.multi_user_enabled", True),
            patch("app.utils.user_scope.get_current_owner_id", return_value="alice"),
            patch("app.utils.file_queries.settings.enable_search", True),
            # A misbehaving index that returns a foreign document despite the allowlist.
            patch(SEARCH, return_value=_hits(mine, theirs)) as search,
        ):
            response = client.get("/files", params={"search": "contract"})

        assert response.status_code == 200
        assert "mine-scan.pdf" in response.text
        assert "contract-alice.pdf" in response.text
        assert "theirs-scan.pdf" not in response.text
        assert "contract-bob.pdf" not in response.text
        # The index is asked only about documents alice may see.
        assert sorted(search.call_args.kwargs["file_ids"]) == sorted([mine.id, mine_by_name.id])
        assert theirs_by_name.id not in search.call_args.kwargs["file_ids"]

    def test_admin_does_not_find_private_documents_of_others(self, client, db_session):
        private = _file(db_session, "private-scan.pdf", owner_id="alice", is_private=True)

        with (
            patch("app.utils.user_scope.settings.multi_user_enabled", True),
            patch("app.utils.user_scope.get_current_owner_id", return_value="admin"),
            patch("app.utils.file_queries.settings.enable_search", True),
            patch(SEARCH, return_value=_hits(private)),
        ):
            by_text = client.get("/files", params={"search": "contract"})
            by_name = client.get("/files", params={"search": "private"})

        assert "private-scan.pdf" not in by_text.text
        assert "private-scan.pdf" not in by_name.text

    def test_no_accessible_documents_skips_the_index(self, client, db_session):
        _file(db_session, "theirs.pdf", owner_id="bob")

        with (
            patch("app.utils.user_scope.settings.multi_user_enabled", True),
            patch("app.utils.user_scope.get_current_owner_id", return_value="alice"),
            patch("app.utils.file_queries.settings.enable_search", True),
            patch(SEARCH) as search,
        ):
            response = client.get("/files", params={"search": "theirs"})

        search.assert_not_called()
        assert "theirs.pdf" not in response.text
