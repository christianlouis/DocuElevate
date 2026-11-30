"""End-to-end tests for embed_metadata_into_pdf on real files (temp-file write and no-metadata fallback)."""

from unittest.mock import MagicMock, patch

import pypdf
import pytest

from app.tasks.embed_metadata_into_pdf import _write_pdf_metadata, embed_metadata_into_pdf

METADATA = {"filename": "2026-01-02_Rechnung", "absender": "ACME", "document_type": "Invoice", "tags": ["a", "b"]}


def _make_pdf(path, pages=3):
    writer = pypdf.PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    with open(path, "wb") as fh:
        writer.write(fh)


def _run(tmp_path, source):
    db = MagicMock()
    db.query.return_value.filter_by.return_value.first.return_value = None
    session = MagicMock()
    session.return_value.__enter__.return_value = db
    embed_metadata_into_pdf.request.id = "embed-task"
    with (
        patch("app.tasks.embed_metadata_into_pdf.settings") as mock_settings,
        patch("app.tasks.embed_metadata_into_pdf.SessionLocal", session),
        patch("app.tasks.embed_metadata_into_pdf.log_task_progress") as mock_log,
        patch("app.tasks.embed_metadata_into_pdf.finalize_document_storage") as mock_finalize,
    ):
        mock_settings.workdir = str(tmp_path)
        result = embed_metadata_into_pdf.__wrapped__(str(source), "text", METADATA, 42)
    return result, mock_log, mock_finalize


@pytest.mark.unit
def test_write_pdf_metadata_keeps_source_and_writes_target(tmp_path):
    source = tmp_path / "in.pdf"
    _make_pdf(source, pages=5)
    before = source.read_bytes()

    _write_pdf_metadata(str(source), str(tmp_path / "out.pdf"), METADATA)

    assert source.read_bytes() == before
    reader = pypdf.PdfReader(str(tmp_path / "out.pdf"))
    assert len(reader.pages) == 5
    assert reader.metadata.title == "2026-01-02_Rechnung"
    assert reader.metadata.author == "ACME"
    assert reader.metadata["/Keywords"] == "a, b"


@pytest.mark.unit
def test_embed_writes_complete_pdf_with_metadata(tmp_path):
    (tmp_path / "tmp").mkdir()
    source = tmp_path / "tmp" / "scan.pdf"
    _make_pdf(source, pages=4)

    result, _log, mock_finalize = _run(tmp_path, source)

    assert result["status"] == "Metadata embedded"
    reader = pypdf.PdfReader(result["file"])
    assert len(reader.pages) == 4
    assert reader.metadata.subject == "Invoice"
    mock_finalize.delay.assert_called_once()
    assert not list(tmp_path.rglob("*.out"))


@pytest.mark.unit
def test_unreadable_pdf_is_delivered_without_embedded_metadata(tmp_path):
    (tmp_path / "tmp").mkdir()
    source = tmp_path / "tmp" / "broken.pdf"
    payload = b"%PDF-1.4 this is not a parseable pdf body"
    source.write_bytes(payload)

    result, mock_log, mock_finalize = _run(tmp_path, source)

    assert result["status"] == "Metadata saved without PDF embedding"
    with open(result["file"], "rb") as fh:
        assert fh.read() == payload
    assert (tmp_path / "processed" / "2026-01-02_Rechnung.json").exists()
    mock_finalize.delay.assert_called_once()
    steps = [(c.args[1], c.args[2]) for c in mock_log.call_args_list]
    assert ("modify_pdf", "skipped") in steps
    assert ("embed_metadata_into_pdf", "success") in steps
    assert ("embed_metadata_into_pdf", "failure") not in steps


@pytest.mark.unit
def test_claim_processed_path_never_hands_out_the_same_path_twice(tmp_path):
    from app.tasks.embed_metadata_into_pdf import _claim_processed_path

    first = _claim_processed_path(str(tmp_path), "2026-01-02_Rechnung", "t")
    second = _claim_processed_path(str(tmp_path), "2026-01-02_Rechnung", "t")

    assert first == str(tmp_path / "2026-01-02_Rechnung.pdf")
    assert second == str(tmp_path / "2026-01-02_Rechnung-0001.pdf")


@pytest.mark.unit
def test_claim_processed_path_retries_when_another_worker_wins_the_race(tmp_path):
    from app.tasks import embed_metadata_into_pdf as module

    taken = str(tmp_path / "Doc.pdf")
    free = str(tmp_path / "Doc-0001.pdf")
    with open(taken, "wb"):
        pass
    # The existence check still says "Doc.pdf" is free, as it would right before another worker creates it.
    with patch.object(module, "get_unique_filepath_with_counter", side_effect=[taken, free]):
        assert module._claim_processed_path(str(tmp_path), "Doc", "t") == free


@pytest.mark.unit
def test_paperless_user_integration_uploads_with_broken_sidecar(tmp_path):
    from app.tasks.upload_to_user_integration import _upload_paperless

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    (tmp_path / "doc.json").write_text('{"absender": "A"}\n}', encoding="utf-8")
    done = MagicMock()
    done.json.return_value = [{"status": "SUCCESS", "related_document": 5}]
    with (
        patch("requests.post", return_value=MagicMock(text='"tid"')),
        patch("requests.get", return_value=done),
        patch("time.sleep"),
    ):
        result = _upload_paperless(
            str(pdf), {"host": "http://p", "custom_fields_mapping": {"absender": "Sender"}}, {"api_token": "t"}, "x"
        )

    assert result["status"] == "Completed"
    assert result["paperless_document_id"] == 5
