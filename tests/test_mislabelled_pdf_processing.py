"""Exercise the PDF intake and conversion handoffs with synthetic uploads (#1703)."""

import base64
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from zipfile import ZIP_STORED, ZipFile

import pytest
from pypdf import PdfWriter
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileRecord
from app.tasks.convert_to_pdf import convert_to_pdf
from app.tasks.process_document import process_document
from app.tasks.split_on_ingest import split_incoming_document
from app.utils.einvoice import extract_embedded_xml
from app.utils.pdf_security import INVALID_PDF_ERROR_CODE, XML_PDF_ERROR_CODE, ZIP_PDF_ERROR_CODE

pytestmark = [pytest.mark.unit, pytest.mark.requires_db]
INVOICE = Path(__file__).parent / "fixtures" / "einvoice" / "xrechnung_cii_transfer.xml"


def _pdf(pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture
def worker(db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    """Keep local parsing and record updates real, capturing outgoing work instead of publishing it."""
    factory = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "split_on_ingest_enabled", True)
    monkeypatch.setattr(settings, "vector_index_enabled", True)
    monkeypatch.setattr(settings, "scan_cleanup_enabled", False)
    monkeypatch.setattr(settings, "enable_text_quality_check", False)
    calls = MagicMock()
    with (
        patch("app.tasks.process_document.SessionLocal", factory),
        patch("app.tasks.process_document.log_task_progress", calls.progress),
        patch("app.tasks.process_document.mark_bulk_processing"),
        patch("app.tasks.process_document.mark_bulk_terminal_failure", calls.failure),
        patch("app.tasks.process_document.process_with_ocr.delay", calls.ocr),
        patch("app.tasks.process_document.extract_metadata_with_gpt.delay", calls.extract),
        patch("app.tasks.process_document.celery.send_task", calls.convert),
        patch("app.tasks.split_on_ingest.split_incoming_document.delay", calls.split),
    ):
        yield calls


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (b"PK\x03\x04archive", ZIP_PDF_ERROR_CODE),
        (b'<?xml version="1.0"?><report>%PDF-1.7</report>', XML_PDF_ERROR_CODE),
        (b"JVBERi0xLjQ=\nAAAA", INVALID_PDF_ERROR_CODE),
    ],
)
def test_unusable_input_stops_before_pdf_tools(
    worker: MagicMock, db_session: Session, tmp_path: Path, payload: bytes, error: str, forced: bool
) -> None:
    source = tmp_path / "example.pdf"
    source.write_bytes(payload)
    with (
        patch("app.tasks.process_document._pdf_page_count") as count,
        patch("app.tasks.process_document._try_repair_pdf") as repair,
        patch("app.tasks.process_document._extract_text_with_strict_pdf_fallback") as fallback,
        patch("app.tasks.process_document._read_document_pdf") as read,
    ):
        result = process_document.run(str(source), force_cloud_ocr=forced)
    assert result["error_code"] == error
    worker.failure.assert_called_once_with(result["file_id"], result["error"])
    for mock in (count, repair, fallback, read, worker.split, worker.convert, worker.ocr, worker.extract):
        mock.assert_not_called()
    record = db_session.get(FileRecord, result["file_id"])
    assert Path(record.original_file_path).read_bytes() == Path(record.local_filename).read_bytes() == payload


@pytest.mark.parametrize("missing_mime_map", [False, True])
@pytest.mark.parametrize(
    ("staged_name", "original_name", "mime", "payload"),
    [
        ("letter.docx", "letter.docx", "application/pdf", b"PK\x03\x04document"),
        ("photo.jpg", "scan.pdf", "image/jpeg", b"\xff\xd8\xff\xe0image"),
    ],
)
def test_known_staged_type_takes_precedence_over_pdf_labels(
    worker: MagicMock,
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_mime_map: bool,
    staged_name: str,
    original_name: str,
    mime: str,
    payload: bytes,
) -> None:
    if missing_mime_map:
        monkeypatch.setattr("mimetypes.guess_type", lambda path, strict=True: (None, None))
    source = tmp_path / staged_name
    source.write_bytes(payload)
    record = FileRecord(
        filehash="staged",
        original_filename=original_name,
        mime_type=mime,
        original_file_path=str(source),
        local_filename=str(source),
        file_size=len(payload),
    )
    db_session.add(record)
    db_session.commit()
    result = process_document.run(str(source), original_filename=original_name, file_id=record.id, fresh_intake=True)
    assert result["status"] == "Queued for PDF conversion"
    assert Path(result["file"]).suffix == source.suffix
    worker.convert.assert_called_once()
    assert worker.convert.call_args.args == ("app.tasks.convert_to_pdf.convert_to_pdf",)
    assert worker.convert.call_args.kwargs["args"] == [result["file"], original_name]
    assert worker.convert.call_args.kwargs["kwargs"]["file_id"] == record.id
    worker.failure.assert_not_called()
    assert source.read_bytes() == payload


def test_zip_with_stored_pdf_is_never_recovered(worker: MagicMock, tmp_path: Path) -> None:
    source = tmp_path / "stack.pdf"
    with ZipFile(source, "w", compression=ZIP_STORED) as archive:
        archive.writestr("scan.pdf", _pdf(2))
    with patch("app.tasks.process_document._try_repair_pdf") as repair:
        result = process_document.run(str(source))
    assert result["error_code"] == ZIP_PDF_ERROR_CODE
    assert "ZIP" in result["error"] and "unpack" in result["error"].lower()
    repair.assert_not_called()
    worker.split.assert_not_called()
    worker.ocr.assert_not_called()


@pytest.mark.parametrize("encoded", [True, False])
def test_new_and_reprocessed_pdfs_keep_the_original(
    worker: MagicMock, db_session: Session, tmp_path: Path, encoded: bool
) -> None:
    source = tmp_path / "scan.pdf"
    pdf = _pdf()
    received = base64.encodebytes(pdf) if encoded else pdf
    source.write_bytes(received)
    new = process_document.run(str(source))
    assert new["status"] == "Queued for OCR"
    record = db_session.get(FileRecord, new["file_id"])
    original = Path(record.original_file_path)
    first = Path(record.local_filename)
    assert first.read_bytes() == pdf
    assert first.parent == tmp_path / "tmp" and original.parent == tmp_path / "original"
    worker.ocr.assert_called_once_with(first.name, record.id, language=None)
    again = process_document.run(str(original), file_id=record.id, force_cloud_ocr=True)
    db_session.refresh(record)
    assert again["status"] == "Queued for forced OCR"
    assert record.local_filename != str(first)
    assert Path(record.local_filename).read_bytes() == pdf
    assert original.read_bytes() == received
    repairs = [c for c in worker.progress.call_args_list if c.args[1] == "repair_pdf"]
    assert len(repairs) == (2 if encoded else 0)
    assert all(c.args[2] == "success" and c.kwargs["detail"] == "repaired_base64" for c in repairs)


def test_split_worker_receives_the_decoded_pages(worker: MagicMock, db_session: Session, tmp_path: Path) -> None:
    source = tmp_path / "stack.pdf"
    pdf = _pdf(2)
    received = base64.encodebytes(pdf)
    source.write_bytes(received)
    result = process_document.run(str(source))
    assert result["status"] == "Queued for split check"
    worker.split.assert_called_once()
    with (
        patch("app.tasks.split_on_ingest.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.tasks.split_on_ingest.log_task_progress"),
        patch("app.tasks.split_on_ingest.analyse_pdf", return_value={"status": "single"}) as analyse,
        patch.object(process_document, "delay") as resume,
    ):
        split_incoming_document.run(*worker.split.call_args.args, **worker.split.call_args.kwargs)
    assert analyse.call_args.args[0] == resume.call_args.args[0] == result["file"]
    assert Path(result["file"]).read_bytes() == pdf
    record = db_session.get(FileRecord, result["file_id"])
    assert Path(record.original_file_path).read_bytes() == received


def test_rerun_checks_the_selected_repair_source(worker: MagicMock, db_session: Session, tmp_path: Path) -> None:
    source = tmp_path / "original.pdf"
    source.write_bytes(b"PK\x03\x04")
    repaired = tmp_path / "repaired.pdf"
    repaired.write_bytes(_pdf())
    record = FileRecord(
        filehash="existing",
        original_filename="scan.pdf",
        original_file_path=str(source),
        local_filename=str(repaired),
        file_size=source.stat().st_size,
        mime_type="application/pdf",
    )
    db_session.add(record)
    db_session.commit()
    with patch("app.tasks.process_document.completed_repair_source", return_value=str(repaired)) as select:
        result = process_document.run(str(source), file_id=record.id)
    select.assert_called_once()
    assert result["status"] == "Queued for OCR"
    assert Path(result["file"]).read_bytes() == repaired.read_bytes()
    assert source.read_bytes() == b"PK\x03\x04"


@pytest.mark.parametrize("forced", [False, True])
def test_invoice_conversion_continues_once_on_the_rendered_pdf(
    worker: MagicMock, db_session: Session, tmp_path: Path, forced: bool
) -> None:
    xml = INVOICE.read_bytes()
    source = tmp_path / "staged.bin"
    source.write_bytes(xml)
    result = process_document.run(
        str(source), original_filename="bill.PDF", owner_id="alice", force_cloud_ocr=forced, quality_level="standard"
    )
    record = db_session.get(FileRecord, result["file_id"])
    assert result["status"] == "Queued for PDF conversion"
    assert record.original_filename == "bill.PDF"
    assert Path(record.local_filename).suffix == ".xml"
    worker.convert.assert_called_once()
    request = worker.convert.call_args
    assert request.args == ("app.tasks.convert_to_pdf.convert_to_pdf",)
    assert request.kwargs["args"] == [record.local_filename, "bill.xml"]
    options = request.kwargs["kwargs"]
    assert options["file_id"] == record.id and options["owner_id"] == "alice"
    assert options["quality_level"] == "standard"
    worker.ocr.assert_not_called()
    worker.split.assert_not_called()
    with (
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.mark_bulk_processing"),
        patch("app.tasks.convert_to_pdf.requests.post") as post,
        patch.object(process_document, "delay") as resume,
    ):
        rendered = convert_to_pdf.run(*request.kwargs["args"], **options)
    post.assert_not_called()
    resume.assert_called_once()
    assert resume.call_args.args == (rendered,)
    assert resume.call_args.kwargs["original_filename"] == "bill.pdf"
    assert extract_embedded_xml(rendered) == xml
    continued = process_document.run(*resume.call_args.args, **resume.call_args.kwargs)
    db_session.refresh(record)
    assert continued["file_id"] == record.id and db_session.query(FileRecord).count() == 1
    assert Path(record.local_filename).read_bytes() == Path(rendered).read_bytes()
    assert Path(record.original_file_path).read_bytes() == xml
    worker.convert.assert_called_once()
    downstream = worker.ocr if forced else worker.extract
    downstream.assert_called_once()
    assert downstream.call_args.args[0] == Path(record.local_filename).name
    assert downstream.call_args.kwargs["quality_level"] == "standard"


def test_index_only_defers_conversion_for_a_pdf_typed_invoice(
    worker: MagicMock, db_session: Session, tmp_path: Path
) -> None:
    original = tmp_path / "source.bin"
    original.write_bytes(INVOICE.read_bytes())
    record = FileRecord(
        filehash="invoice",
        file_size=original.stat().st_size,
        mime_type="application/pdf",
        original_filename="bill.bin",
        original_file_path=str(original),
        local_filename=str(original),
    )
    db_session.add(record)
    db_session.commit()
    result = process_document.run(str(original), file_id=record.id, index_only=True, force_cloud_ocr=True)
    db_session.refresh(record)
    assert result["status"] == "Index-first pending OCR"
    assert result["detail"] == "PDF conversion is required"
    assert record.local_filename == record.original_file_path == str(original)
    assert original.read_bytes() == INVOICE.read_bytes()
    assert not list((tmp_path / "tmp").iterdir())
    worker.convert.assert_not_called()
    worker.ocr.assert_not_called()
    worker.extract.assert_not_called()

    # A full rerun uses the original MIME type even without a .pdf extension.
    rerun = process_document.run(str(original), file_id=record.id)
    db_session.refresh(record)
    assert rerun["status"] == "Queued for PDF conversion"
    worker.convert.assert_called_once()
    assert worker.convert.call_args.kwargs["args"] == [record.local_filename, "bill.xml"]
    assert Path(record.local_filename).read_bytes() == original.read_bytes() == INVOICE.read_bytes()


def _word() -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<w/>")
    return stream.getvalue()


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize(
    ("payload", "asked", "extension", "mime"),
    [
        (_word(), False, ".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        (b"\xff\xd8\xff\xe0image", False, ".jpg", "image/jpeg"),
        (b"Kursliste\n1. Montag\n", True, ".txt", "text/plain"),
        (b"<html><body>Hello</body></html>", True, ".html", "text/html"),
    ],
)
def test_other_documents_named_pdf_are_converted(
    worker: MagicMock,
    db_session: Session,
    tmp_path: Path,
    payload: bytes,
    asked: bool,
    extension: str,
    mime: str,
    forced: bool,
) -> None:
    source = tmp_path / "letter.pdf"
    source.write_bytes(payload)
    result = process_document.run(str(source), convert_content=asked, force_cloud_ocr=forced)
    worker.convert.assert_called_once()
    assert worker.convert.call_args.kwargs["args"] == [result["file"], f"letter{extension}"]
    assert result["file"].endswith(extension)
    record = db_session.get(FileRecord, result["file_id"])
    assert record.mime_type == mime
    assert record.original_filename == "letter.pdf"
    assert Path(record.original_file_path).read_bytes() == payload
    worker.ocr.assert_not_called()


@pytest.mark.parametrize("payload", [b"Kursliste\n1. Montag\n", b"<html><body>404</body></html>"])
def test_text_and_web_pages_wait_for_the_person(
    worker: MagicMock, db_session: Session, tmp_path: Path, payload: bytes
) -> None:
    source = tmp_path / "letter.pdf"
    source.write_bytes(payload)
    result = process_document.run(str(source))
    worker.convert.assert_not_called()
    record = db_session.get(FileRecord, result["file_id"])
    assert record.mime_type.startswith("text/")

    # Converted once, it is read again the same way.
    record.processed_file_path = str(tmp_path / "filed.pdf")
    db_session.commit()
    process_document.run(record.original_file_path, original_filename="letter.pdf", file_id=record.id)
    worker.convert.assert_called_once()
