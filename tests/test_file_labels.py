"""Labels shown in the document list."""

from types import SimpleNamespace

from app.utils.file_labels import document_list_labels


def test_labels_use_recognised_data() -> None:
    record = SimpleNamespace(
        original_filename="scan_001.pdf",
        document_title="Hotelrechnung",
        ai_metadata='{"document_type": "Rechnung", "absender": "Hotel X", "tags": ["Hotel", "Unknown"]}',
    )
    labels = document_list_labels(record)
    assert labels == {
        "title": "Hotelrechnung",
        "type": "Rechnung",
        "sender": "Hotel X",
        "tags": ["Hotel"],
        "summary": None,
        "signature": None,
    }


def test_labels_fall_back_to_original_name() -> None:
    record = SimpleNamespace(original_filename="a.pdf", document_title=None, ai_metadata="not json")
    labels = document_list_labels(record)
    assert labels["title"] == "a.pdf"
    assert labels["type"] is None and labels["tags"] == []
