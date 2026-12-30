"""Tests for app/utils/document_summary.py."""

import json

import pytest

from app.models import FileRecord, IntegrationDirection, UserIntegration
from app.utils.document_summary import (
    TEXT_EXCERPT_LENGTH,
    build_document_summary,
    build_text_excerpt,
    destination_brand,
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


def _due(cents, currency: str = "EUR") -> dict:
    return {"kind": "payment_due", "amount_cents": cents, "currency": currency}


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

    def test_date_comes_from_the_filename(self):
        meta = {"filename": "2026-11-03_Stromrechnung"}
        assert build_document_summary(_record(ai_metadata=json.dumps(meta)))["date"] == "2026-11-03"
        meta["date"] = "2026-10-31"
        assert build_document_summary(_record(ai_metadata=json.dumps(meta)))["date"] == "2026-10-31"
        assert build_document_summary(_record(ai_metadata=json.dumps({"filename": "Brief"})))["date"] is None

    @pytest.mark.parametrize(
        ("meta", "expected"),
        [
            ({"facts": [_due(123421)], "monetary_amounts": ["1.234,21 EUR", "19 %"], "language": "de"}, "1.234,21 EUR"),
            ({"facts": [_due(123421, "USD")], "language": "en"}, "1,234.21 USD"),
            ({"facts": [_due(1000), _due(1000)]}, "10,00 EUR"),
            ({"facts": [_due(1000), _due(2000)], "monetary_amounts": ["10 EUR"]}, None),
            (
                {"facts": [{"kind": "price_change", "amount_cents": 500}], "monetary_amounts": ["84,50 EUR"]},
                "84,50 EUR",
            ),
            ({"monetary_amounts": ["10 EUR", "20 EUR"]}, None),
            (
                {"monetary_amounts": [{"label": "net", "amount_cents": 100}, {"label": "gross", "amount_cents": 119}]},
                "1,19 EUR",
            ),
            ({"monetary_amounts": [{"label": "net", "amount_cents": 100}]}, None),
            ({"betrag": "5 EUR", "facts": [_due(1000)]}, "5 EUR"),
            ({"facts": "none", "monetary_amounts": "10 EUR"}, None),
            ({"facts": [_due(None), _due("12")]}, None),
        ],
    )
    def test_amount_only_when_there_is_no_doubt(self, meta, expected):
        assert build_document_summary(_record(ai_metadata=json.dumps(meta)))["amount"] == expected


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
        assert [d["brand"] for d in result] == ["paperless", "google_drive", "foo_bar"]

    @pytest.mark.parametrize(
        ("kind", "config", "brand"),
        [
            ("dropbox", '{"folder": "/Post"}', "dropbox"),
            ("s3", '{"bucket": "post"}', "amazon_s3"),
            ("s3", '{"endpoint_url": "https://s3.eu-central-1.amazonaws.com"}', "amazon_s3"),
            ("s3", '{"endpoint_url": "https://fsn1.your-objectstorage.com"}', "hetzner"),
            ("s3", '{"endpoint_url": "https://your-objectstorage.com.example.org"}', "s3"),
            ("s3", '{"endpoint_url": "http://[broken"}', "s3"),
            ("s3", None, "s3"),
            ("sftp", '{"host": "u1.your-storagebox.de"}', "hetzner"),
            ("sftp", '{"host": "nas.local"}', "sftp"),
            ("webdav", "no json", "webdav"),
            ("webdav", "[]", "webdav"),
            (None, None, None),
        ],
    )
    def test_brand_is_the_service_behind_the_protocol(self, kind, config, brand):
        assert destination_brand(kind, config) == brand

    def test_does_not_reveal_other_owners_integration_name(self, db_session):
        other = self._integration(db_session, "mallory", "Secret name")
        record = _record(owner_id="alice")
        result = label_destinations(db_session, record, [{"destination": f"user_integration_{other.id}"}])
        assert result[0]["label"] == "Personal destination"
        assert result[0]["kind"] is None
