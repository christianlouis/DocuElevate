"""Tests for app/utils/document_summary.py."""

import json

import pytest

from app.models import FileRecord, IntegrationDirection, UserIntegration
from app.utils.document_summary import (
    TEXT_EXCERPT_LENGTH,
    build_document_summary,
    build_text_excerpt,
    label_destinations,
)


def _record(**kwargs) -> FileRecord:
    defaults = {
        "filehash": "h",
        "original_filename": "a.pdf",
        "local_filename": "/tmp/a.pdf",
        "file_size": 1,
        "mime_type": "application/pdf",
    }
    defaults.update(kwargs)
    return FileRecord(**defaults)


@pytest.mark.unit
class TestBuildDocumentSummary:
    def test_empty_metadata_falls_back_to_document_title(self):
        summary = build_document_summary(_record(document_title="Vertrag"))
        assert summary["title"] == "Vertrag"
        assert summary["sender"] is None
        assert summary["tags"] == []

    def test_invalid_json_is_ignored(self):
        summary = build_document_summary(_record(ai_metadata="not json"))
        assert summary["title"] is None

    def test_prefers_correspondent_and_skips_unknown(self):
        meta = {"correspondent": "Unknown", "absender": "ACME GmbH", "betrag": "12,50 EUR", "tags": "a, b, a"}
        summary = build_document_summary(_record(ai_metadata=json.dumps(meta)))
        assert summary["sender"] == "ACME GmbH"
        assert summary["amount"] == "12,50 EUR"
        assert summary["tags"] == ["a", "b"]

    def test_nested_values_are_not_returned(self):
        summary = build_document_summary(_record(ai_metadata=json.dumps({"title": {"x": 1}, "date": ["2026"]})))
        assert summary["title"] is None
        assert summary["date"] is None


@pytest.mark.unit
def test_text_excerpt_truncates():
    result = build_text_excerpt(_record(ocr_text="x" * (TEXT_EXCERPT_LENGTH + 10)))
    assert len(result["text_excerpt"]) == TEXT_EXCERPT_LENGTH
    assert result["text_length"] == TEXT_EXCERPT_LENGTH + 10
    assert build_text_excerpt(_record(ocr_text=None)) == {"text_excerpt": None, "text_length": 0}


@pytest.mark.unit
class TestLabelDestinations:
    def _integration(self, db_session, owner: str, name: str) -> UserIntegration:
        integration = UserIntegration(
            owner_id=owner,
            direction=IntegrationDirection.DESTINATION,
            integration_type="GOOGLE_DRIVE",
            name=name,
        )
        db_session.add(integration)
        db_session.commit()
        return integration

    def test_labels_builtin_and_own_integration(self, db_session):
        own = self._integration(db_session, "alice", "Migration google_drive")
        record = _record(owner_id="alice")
        result = label_destinations(
            db_session,
            record,
            [{"destination": "paperless"}, {"destination": f"user_integration_{own.id}"}, {"destination": "foo_bar"}],
        )
        assert [d["label"] for d in result] == ["Paperless-ngx", "Migration google_drive", "Foo Bar"]
        assert result[1]["kind"] == "google_drive"

    def test_does_not_reveal_other_owners_integration_name(self, db_session):
        other = self._integration(db_session, "mallory", "Secret name")
        record = _record(owner_id="alice")
        result = label_destinations(db_session, record, [{"destination": f"user_integration_{other.id}"}])
        assert result[0]["label"] == "Personal destination"
        assert result[0]["kind"] is None
