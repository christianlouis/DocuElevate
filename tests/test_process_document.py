"""
Unit tests for the process_document task.

These tests verify that the process_document task correctly handles file processing
and doesn't cause DetachedInstanceError when accessing database objects.
"""

from contextlib import nullcontext
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import MagicMock, patch

import pypdf
import pytest
from pypdf.errors import LimitReachedError, PdfReadError

from app.models import FileRecord, ProcessingLog
from app.tasks.process_document import _extract_text_with_strict_pdf_fallback, process_document
from app.utils.step_manager import get_file_step_status, update_step_status


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_stores_file_id_before_session_closes(db_session, tmp_path):
    """
    Test that process_document stores file_id before the database session closes.
    This prevents DetachedInstanceError when accessing the file_id after the session ends.
    """
    # Create a test PDF file with embedded text
    test_pdf = tmp_path / "test.pdf"
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
/Resources <<
/Font <<
/F1 <<
/Type /Font
/Subtype /Type1
/BaseFont /Helvetica
>>
>>
>>
/Contents 4 0 R
>>
endobj
4 0 obj
<<
/Length 44
>>
stream
BT
/F1 12 Tf
100 700 Td
(Test content) Tj
ET
endstream
endobj
xref
0 5
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
0000000306 00000 n
trailer
<<
/Size 5
/Root 1 0 R
>>
startxref
399
%%EOF
"""
    test_pdf.write_bytes(pdf_content)

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.extract_metadata_with_gpt") as mock_extract,
    ):
        # Setup mocks
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_extract.delay = MagicMock()

        # Get the actual function from the task (skip decorators)
        # The task function signature is: def process_document(self, original_local_file: str)
        task_run_func = process_document.run

        # Call the task's run method directly
        result = task_run_func(str(test_pdf))

        # Verify that the task completed successfully
        assert "file_id" in result
        assert result["status"] == "Text extracted locally"

        # Verify that a FileRecord was created
        file_record = db_session.query(FileRecord).first()
        assert file_record is not None
        assert file_record.original_filename == "test.pdf"

        # Verify that extract_metadata_with_gpt was called with the file_id
        # This would fail if file_id wasn't extracted before the session closed
        mock_extract.delay.assert_called_once()
        call_args = mock_extract.delay.call_args
        assert call_args[0][2] == file_record.id  # Third argument should be file_id


@pytest.mark.unit
@pytest.mark.requires_db
def test_index_first_persists_embedded_text_without_metadata_pipeline(db_session, tmp_path):
    immutable_pdf = tmp_path / "original.pdf"
    immutable_pdf.write_bytes(b"%PDF-1.4")
    working_pdf = tmp_path / "working.pdf"
    working_pdf.write_bytes(b"%PDF-1.4")
    record = FileRecord(
        filehash="abc",
        original_filename="index-first.pdf",
        local_filename=str(working_pdf),
        original_file_path=str(immutable_pdf),
        file_size=8,
        mime_type="application/pdf",
    )
    db_session.add(record)
    db_session.commit()
    file_id = record.id

    with (
        patch("app.tasks.process_document.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.vector_index.index_document_vectors.delay") as index_vectors,
    ):
        from app.tasks.process_document import _complete_index_first_document

        result = _complete_index_first_document(
            task_id="index-task",
            file_id=file_id,
            extracted_text="Project deadline IN\x0012345678.\n",
            original_filename="index-first.pdf",
            original_input_path=str(working_pdf),
            working_path=str(working_pdf),
        )

    record = db_session.query(FileRecord).filter(FileRecord.id == file_id).one()
    assert result["status"] == "Queued for vector indexing"
    assert record.ocr_text == "Project deadline IN12345678."
    assert "\x00" not in record.ocr_text
    assert record.document_title == "index-first"
    assert record.local_filename == str(immutable_pdf)
    assert not working_pdf.exists()
    index_vectors.assert_called_once_with(record.id, source_task_id="index-task")


@pytest.mark.unit
@pytest.mark.requires_db
def test_index_first_pending_never_deletes_only_remaining_source(db_session, tmp_path):
    only_copy = tmp_path / "only-copy.pdf"
    only_copy.write_bytes(b"%PDF-1.4")
    record = FileRecord(
        filehash="only-copy",
        original_filename="only-copy.pdf",
        local_filename=str(only_copy),
        original_file_path=None,
        file_size=8,
        mime_type="application/pdf",
    )
    db_session.add(record)
    db_session.commit()

    with (
        patch("app.tasks.process_document.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.process_document.log_task_progress") as progress,
    ):
        from app.tasks.process_document import _mark_index_first_pending

        result = _mark_index_first_pending(
            "index-task",
            record.id,
            "No usable embedded text",
            original_input_path=str(only_copy),
            working_path=str(only_copy),
            embedded_text_checked=True,
        )

    db_session.refresh(record)
    assert result["status"] == "Index-first pending OCR"
    assert only_copy.exists()
    assert record.local_filename == str(only_copy)
    assert any(
        call.args[1:4] == ("check_text", "success", "No embedded text found; deferred to the corpus OCR pass")
        for call in progress.call_args_list
    )
    assert any(
        call.args[1:4] == ("extract_text", "skipped", "No embedded text available; deferred to the corpus OCR pass")
        for call in progress.call_args_list
    )


@pytest.mark.unit
def test_converted_file_is_recognised_by_its_original(db_session, tmp_path):
    """The same Word or image file is a duplicate, although every conversion writes a different PDF."""
    converted = tmp_path / "letter.pdf"
    converted.write_bytes(b"second conversion")
    original = FileRecord(filehash="a" * 64, original_filename="letter.pdf", local_filename="x", file_size=1)
    db_session.add(original)
    db_session.commit()

    with (
        patch("app.tasks.process_document.SessionLocal") as session,
        patch("app.tasks.process_document.log_task_progress"),
    ):
        session.return_value.__enter__.return_value = db_session
        session.return_value.__exit__.return_value = None
        result = process_document.run(str(converted), source_filehash="a" * 64)

    assert result["status"] == "duplicate_file"
    assert result["original_file_id"] == original.id
    assert db_session.get(FileRecord, result["file_id"]).filehash == "a" * 64


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_duplicate_file(db_session, tmp_path):
    """
    Test that duplicate files are detected and processing is skipped.
    """
    # Create a test PDF file
    test_pdf = tmp_path / "test.pdf"
    test_pdf.write_bytes(b"test content")

    # Pre-create a FileRecord with the same hash
    from app.utils import hash_file

    filehash = hash_file(str(test_pdf))

    existing_record = FileRecord(
        filehash=filehash,
        original_filename="existing.pdf",
        local_filename="/tmp/existing.pdf",
        file_size=100,
        mime_type="application/pdf",
    )
    db_session.add(existing_record)
    db_session.commit()
    existing_id = existing_record.id

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.log_task_progress"),
    ):
        # Setup mocks
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        # Call the task's run method directly
        result = process_document.run(str(test_pdf))

        # Verify that duplicate was detected
        assert result["status"] == "duplicate_file"
        assert result["original_file_id"] == existing_id

        # A new duplicate FileRecord is created alongside the original
        assert db_session.query(FileRecord).count() == 2
        duplicate = db_session.query(FileRecord).filter(FileRecord.is_duplicate.is_(True)).first()
        assert duplicate is not None
        assert duplicate.duplicate_of_id == existing_id
        assert result["file_id"] == duplicate.id


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_queues_ocr_for_image_pdf(db_session, tmp_path):
    """
    Test that PDFs without embedded text are queued for OCR processing.
    """
    # Create a test PDF file without text
    test_pdf = tmp_path / "test_image.pdf"
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
>>
endobj
xref
0 4
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
trailer
<<
/Size 4
/Root 1 0 R
>>
startxref
197
%%EOF
"""
    test_pdf.write_bytes(pdf_content)

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.process_with_ocr") as mock_azure,
    ):
        # Setup mocks
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_azure.delay = MagicMock()

        # Call the task's run method directly
        result = process_document.run(str(test_pdf))

        # Verify that OCR was queued
        assert result["status"] == "Queued for OCR"
        assert "file_id" in result

        # Verify that process_with_ocr was called with file_id
        mock_azure.delay.assert_called_once()
        call_args = mock_azure.delay.call_args

        # Verify a FileRecord was created
        file_record = db_session.query(FileRecord).first()
        assert file_record is not None

        # The second argument should be the file_id
        assert call_args[0][1] == file_record.id


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_reprocess_skips_duplicate_check(db_session, tmp_path):
    """
    Test that reprocessing an existing file (with file_id) skips the duplicate check
    and continues processing normally.
    """
    # Create a test PDF file with embedded text
    test_pdf = tmp_path / "test.pdf"
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
/Resources <<
/Font <<
/F1 <<
/Type /Font
/Subtype /Type1
/BaseFont /Helvetica
>>
>>
>>
/Contents 4 0 R
>>
endobj
4 0 obj
<<
/Length 44
>>
stream
BT
/F1 12 Tf
100 700 Td
(Test content) Tj
ET
endstream
endobj
xref
0 5
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
0000000306 00000 n
trailer
<<
/Size 5
/Root 1 0 R
>>
startxref
399
%%EOF
"""
    test_pdf.write_bytes(pdf_content)

    # Pre-create a FileRecord with the same hash (simulating an existing record)
    from app.utils import hash_file

    filehash = hash_file(str(test_pdf))

    existing_record = FileRecord(
        filehash=filehash,
        original_filename="test.pdf",
        local_filename=str(test_pdf),
        file_size=len(pdf_content),
        mime_type="application/pdf",
    )
    db_session.add(existing_record)
    db_session.commit()
    existing_id = existing_record.id

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.extract_metadata_with_gpt") as mock_extract,
    ):
        # Setup mocks
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_extract.delay = MagicMock()

        # Call with file_id to trigger reprocessing (should skip duplicate check)
        result = process_document.run(str(test_pdf), file_id=existing_id)

        # Verify that processing continued (not blocked by duplicate check)
        assert result["status"] == "Text extracted locally"
        assert result["file_id"] == existing_id

        # Verify that extract_metadata_with_gpt was called
        mock_extract.delay.assert_called_once()

        # Verify that only one FileRecord still exists (no new record created)
        assert db_session.query(FileRecord).count() == 1


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_reprocess_nonexistent_file_id(db_session, tmp_path):
    """
    Test that reprocessing with a non-existent file_id returns an error.
    """
    # Create a test PDF file
    test_pdf = tmp_path / "test.pdf"
    test_pdf.write_bytes(b"test content")

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.log_task_progress"),
    ):
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        # Call with a file_id that doesn't exist
        result = process_document.run(str(test_pdf), file_id=99999)

        # Verify error is returned
        assert "error" in result
        assert result["file_id"] == 99999


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_file_not_found(db_session, tmp_path):
    """
    Test that process_document returns an error when the file doesn't exist.
    """
    # Use a non-existent file path
    nonexistent_file = tmp_path / "nonexistent.pdf"

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.log_task_progress"),
    ):
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        # Call with a file that doesn't exist
        result = process_document.run(str(nonexistent_file))

        # Verify error is returned
        assert "error" in result
        assert result["error"] == "File not found"


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_deduplication_disabled(db_session, tmp_path):
    """
    Test that process_document works correctly when deduplication is disabled.
    """
    # Create a test PDF file with embedded text
    test_pdf = tmp_path / "test.pdf"
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
/Resources <<
/Font <<
/F1 <<
/Type /Font
/Subtype /Type1
/BaseFont /Helvetica
>>
>>
>>
/Contents 4 0 R
>>
endobj
4 0 obj
<<
/Length 44
>>
stream
BT
/F1 12 Tf
100 700 Td
(Test content) Tj
ET
endstream
endobj
xref
0 5
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
0000000306 00000 n
trailer
<<
/Size 5
/Root 1 0 R
>>
startxref
399
%%EOF
"""
    test_pdf.write_bytes(pdf_content)

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.extract_metadata_with_gpt") as mock_extract,
    ):
        # Setup mocks - disable deduplication
        mock_settings.workdir = str(tmp_path)
        mock_settings.enable_deduplication = False
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_extract.delay = MagicMock()

        # Call the task's run method directly
        result = process_document.run(str(test_pdf))

        # Verify that the task completed successfully
        assert "file_id" in result
        assert result["status"] == "Text extracted locally"

        # Verify that a FileRecord was created
        file_record = db_session.query(FileRecord).first()
        assert file_record is not None


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_unknown_mime_type(db_session, tmp_path):
    """
    Test that process_document handles files with unknown MIME types correctly,
    falling back to 'application/octet-stream'.
    """
    # Create a test file with an unusual extension that will be treated as non-PDF
    test_file = tmp_path / "test.unknownext"
    test_file.write_bytes(b"\x00\x01\x02 no known type")

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.celery") as mock_celery,
    ):
        # Setup mocks
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_celery.send_task = MagicMock()

        # Call the task's run method directly
        result = process_document.run(str(test_file))

        # Verify that the task completed successfully
        assert "file_id" in result

        # Verify that the mime_type was set to octet-stream fallback
        file_record = db_session.query(FileRecord).first()
        assert file_record is not None
        assert file_record.mime_type == "application/octet-stream"

        # File should be queued for PDF conversion since it's not a PDF
        assert result["status"] == "Queued for PDF conversion"


@pytest.mark.unit
@pytest.mark.requires_db
def test_a_pdf_with_an_encoded_mail_name_is_not_sent_to_the_converter(db_session, tmp_path):
    """An undecoded mail name hides the ``.pdf`` ending, so the content decides (#1604)."""
    test_file = tmp_path / "stored.pdf?="
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with open(test_file, "wb") as stream:
        writer.write(stream)

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.celery") as mock_celery,
        patch("app.tasks.process_document.process_with_ocr") as mock_ocr,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_settings.enable_deduplication = False
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        result = process_document.run(str(test_file), original_filename="=?utf-8?Q?Offer.pdf?=", force_cloud_ocr=True)

    assert result["status"] != "Queued for PDF conversion"
    mock_celery.send_task.assert_not_called()
    assert mock_ocr.delay.call_args.args[0].endswith(".pdf")


@pytest.mark.unit
@pytest.mark.requires_db
@pytest.mark.parametrize("readable", [True, False])
def test_an_old_failed_conversion_is_closed_when_a_pdf_goes_on(db_session, tmp_path, readable):
    """A finished document must not stay "failed" because of a conversion that is not needed any more."""
    test_file = tmp_path / "stored.pdf?="
    if readable:
        writer = pypdf.PdfWriter()
        writer.add_blank_page(width=200, height=200)
        with open(test_file, "wb") as stream:
            writer.write(stream)
    else:
        test_file.write_bytes(b"not a pdf")
    record = FileRecord(
        filehash="old", original_filename="Offer", local_filename=str(test_file), file_size=1, mime_type="x/y"
    )
    other = FileRecord(filehash="other", original_filename="b", local_filename="b", file_size=1, mime_type="x/y")
    db_session.add_all([record, other])
    db_session.commit()
    file_id, other_id = record.id, other.id
    for owner in (file_id, other_id):
        update_step_status(db_session, owner, "convert_to_pdf", "failure", "Status code: 400")
        update_step_status(db_session, owner, "call_gotenberg", "failure", "Status code: 400")

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.celery"),
        patch("app.tasks.process_document.process_with_ocr"),
    ):
        mock_settings.workdir = str(tmp_path)
        mock_settings.enable_deduplication = False
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        process_document.run(str(test_file), original_filename="Offer", file_id=file_id, force_cloud_ocr=True)

    expected = "skipped" if readable else "failure"
    for name in ("convert_to_pdf", "call_gotenberg"):
        assert get_file_step_status(db_session, file_id)[name]["status"] == expected
        assert get_file_step_status(db_session, other_id)[name]["status"] == "failure"


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_force_cloud_ocr(db_session, tmp_path):
    """
    Test that process_document correctly handles force_cloud_ocr flag,
    skipping embedded text extraction and forcing cloud OCR.
    """
    # Create a test PDF file with embedded text
    test_pdf = tmp_path / "test.pdf"
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
/Resources <<
/Font <<
/F1 <<
/Type /Font
/Subtype /Type1
/BaseFont /Helvetica
>>
>>
>>
/Contents 4 0 R
>>
endobj
4 0 obj
<<
/Length 44
>>
stream
BT
/F1 12 Tf
100 700 Td
(Test content) Tj
ET
endstream
endobj
xref
0 5
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
0000000306 00000 n
trailer
<<
/Size 5
/Root 1 0 R
>>
startxref
399
%%EOF
"""
    test_pdf.write_bytes(pdf_content)

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.process_with_ocr") as mock_azure,
    ):
        # Setup mocks
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_azure.delay = MagicMock()

        # Call the task with force_cloud_ocr=True
        result = process_document.run(str(test_pdf), force_cloud_ocr=True)

        # Verify that cloud OCR was queued
        assert result["status"] == "Queued for forced OCR"
        assert "file_id" in result

        # Verify that process_with_ocr was called
        mock_azure.delay.assert_called_once()


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_non_pdf_file(db_session, tmp_path):
    """
    Test that non-PDF files are queued for PDF conversion.
    """
    # Create a test image file
    test_image = tmp_path / "test.jpg"
    test_image.write_bytes(b"fake image content")

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.celery") as mock_celery,
    ):
        # Setup mocks
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_celery.send_task = MagicMock()

        # Call the task's run method directly
        result = process_document.run(str(test_image), owner_id="owner@example.test")

        # Verify that PDF conversion was queued
        assert result["status"] == "Queued for PDF conversion"
        assert "file_id" in result

        # Verify that convert_to_pdf task was queued
        mock_celery.send_task.assert_called_once()
        call_args = mock_celery.send_task.call_args
        assert call_args[0][0] == "app.tasks.convert_to_pdf.convert_to_pdf"
        assert call_args.kwargs["kwargs"] == {
            "owner_id": "owner@example.test",
            "file_id": result["file_id"],
        }


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_pdf_read_error_marks_terminal_failure(db_session, tmp_path):
    """Malformed PDFs are retained and surfaced as an actionable terminal failure."""
    # Create a test PDF file
    test_pdf = tmp_path / "test.pdf"
    pdf_content = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    test_pdf.write_bytes(pdf_content)

    # Mock environment and dependencies
    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch.object(process_document, "retry") as mock_retry,
        patch("app.tasks.process_document.mark_bulk_terminal_failure") as mark_terminal,
    ):
        # Setup mocks
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        # Call the task body directly so Celery's autoretry wrapper does not
        # issue a second retry for the parser exception itself.
        result = process_document._orig_run(
            str(test_pdf),
            original_filename="provided.pdf",
            owner_id="owner@example.test",
            index_only=True,
        )

        assert result["status"] == "Invalid PDF"
        assert result["error_code"] == "invalid_pdf_stream"
        mock_retry.assert_not_called()
        mark_terminal.assert_called_once_with(result["file_id"], result["error"])


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_pdf_parser_limit_marks_terminal_failure(db_session, tmp_path):
    """The pypdf token safety limit is terminal, not a Celery retry."""
    test_pdf = tmp_path / "parser-limit.pdf"
    test_pdf.write_bytes(b"%PDF-1.7\n")

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.open_pdf_reader", side_effect=LimitReachedError("token limit")),
        patch.object(process_document, "retry") as mock_retry,
        patch("app.tasks.process_document.mark_bulk_terminal_failure") as mark_terminal,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        result = process_document._orig_run(
            str(test_pdf),
            original_filename="parser-limit.pdf",
            owner_id="owner@example.test",
            index_only=True,
        )

        assert result["status"] == "Invalid PDF"
        assert result["error_code"] == "pdf_parser_limit"
        mock_retry.assert_not_called()
        mark_terminal.assert_called_once_with(result["file_id"], result["error"])


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_uses_poppler_after_second_parser_limit_in_index_only(db_session, tmp_path):
    """A parser limit during extraction falls back without exposing extracted text."""
    test_pdf = tmp_path / "parser-limit-second-pass.pdf"
    test_pdf.write_bytes(b"%PDF-1.7\n")
    page = MagicMock()
    page.extract_text.return_value = "embedded marker"
    reader = MagicMock()
    reader.pages = [page]

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch(
            "app.tasks.process_document.open_pdf_reader",
            side_effect=[reader, LimitReachedError("token limit")],
        ),
        patch("app.tasks.process_document._extract_text_with_poppler", return_value="Poppler recovered text"),
        patch("app.tasks.vector_index.index_document_vectors.delay") as index_vectors,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        result = process_document._orig_run(
            str(test_pdf),
            original_filename="parser-limit-second-pass.pdf",
            owner_id="owner@example.test",
            index_only=True,
        )

        assert result["status"] == "Queued for vector indexing"
        assert result["text_chars"] == len("Poppler recovered text")
        assert "Poppler recovered text" not in repr(result)
        index_vectors.assert_called_once()


@pytest.mark.unit
@pytest.mark.requires_db
@pytest.mark.parametrize("fail_on", ["check", "extract"])
def test_process_document_uses_poppler_when_pypdf_rejects_abbreviated_filter(db_session, tmp_path, fail_on):
    """Regression: pypdf 7 raises DeprecationError for /Fl streams that older PDF writers produced."""
    from pypdf.errors import DeprecationError

    test_pdf = tmp_path / "abbreviated-filter.pdf"
    test_pdf.write_bytes(b"%PDF-1.7\n")
    page = MagicMock()
    page.extract_text.return_value = "embedded marker"
    reader = MagicMock()
    reader.pages = [page]
    deprecation = DeprecationError("The filter name /Fl is deprecated and has been removed in pypdf 7.0.0.")
    side_effect = [deprecation] if fail_on == "check" else [reader, deprecation]

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document._opens_without_pages", return_value=False),
        patch("app.tasks.process_document.open_pdf_reader", side_effect=side_effect),
        patch("app.tasks.process_document._extract_text_with_poppler", return_value="Poppler text") as poppler,
        patch.object(process_document, "retry") as mock_retry,
        patch("app.tasks.vector_index.index_document_vectors.delay") as index_vectors,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        result = process_document._orig_run(
            str(test_pdf),
            original_filename="abbreviated-filter.pdf",
            owner_id="owner@example.test",
            index_only=True,
        )

        assert result["status"] == "Queued for vector indexing"
        assert result["text_chars"] == len("Poppler text")
        poppler.assert_called_once()
        mock_retry.assert_not_called()
        index_vectors.assert_called_once()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("validator_status", "poppler_diagnostic", "expected", "process_count"),
    [(0, b"", "Recovered text", 2), (0, b"warning", None, 2), (1, b"", None, 1)],
)
def test_strict_pdf_fallback_requires_both_parsers_to_accept_the_file(
    tmp_path, validator_status, poppler_diagnostic, expected, process_count
):
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.7\n")

    def run_parser(args, **kwargs):
        if args[0] == "pdftotext":
            Path(args[-1]).write_text("Recovered text", encoding="utf-8")
            return CompletedProcess(args, 0, stderr=poppler_diagnostic)
        return CompletedProcess(args, validator_status, stderr=b"")

    with patch("app.tasks.process_document.subprocess.run", side_effect=run_parser) as parser:
        assert _extract_text_with_strict_pdf_fallback(str(source)) == expected

    assert parser.call_count == process_count


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_uses_strict_poppler_after_second_pdf_read_error(db_session, tmp_path):
    """A clean alternate-parser recovery handles a pypdf parser disagreement."""
    test_pdf = tmp_path / "strict-recovery.pdf"
    test_pdf.write_bytes(b"%PDF-1.7\n")
    page = MagicMock()
    page.extract_text.return_value = "embedded marker"
    reader = MagicMock()
    reader.pages = [page]

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch(
            "app.tasks.process_document.open_pdf_reader",
            side_effect=[reader, PdfReadError("parser disagreement")],
        ),
        patch(
            "app.tasks.process_document._extract_text_with_strict_pdf_fallback",
            return_value="Strict recovered text",
        ) as strict_fallback,
        patch("app.tasks.vector_index.index_document_vectors.delay") as index_vectors,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        result = process_document._orig_run(
            str(test_pdf),
            original_filename="strict-recovery.pdf",
            owner_id="owner@example.test",
            index_only=True,
        )

        assert result["status"] == "Queued for vector indexing"
        assert result["text_chars"] == len("Strict recovered text")
        assert "Strict recovered text" not in repr(result)
        strict_fallback.assert_called_once()
        assert strict_fallback.call_args.args[0].endswith(".pdf")
        index_vectors.assert_called_once()


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_initializes_file_steps_for_new_file(db_session, tmp_path):
    """
    Test that process_document calls initialize_file_steps for new file records
    so that all mandatory pipeline steps are pre-created as "pending".

    This ensures status tracking reflects the complete expected pipeline from
    the start and prevents incomplete files from being falsely marked as
    "completed" just because the steps that *did* run all succeeded.
    """
    # Create a test PDF file with embedded text
    test_pdf = tmp_path / "test.pdf"
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
/Resources <<
/Font <<
/F1 <<
/Type /Font
/Subtype /Type1
/BaseFont /Helvetica
>>
>>
>>
/Contents 4 0 R
>>
endobj
4 0 obj
<<
/Length 44
>>
stream
BT
/F1 12 Tf
100 700 Td
(Test content) Tj
ET
endstream
endobj
xref
0 5
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
0000000306 00000 n
trailer
<<
/Size 5
/Root 1 0 R
>>
startxref
399
%%EOF
"""
    test_pdf.write_bytes(pdf_content)

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.extract_metadata_with_gpt") as mock_extract,
        patch("app.tasks.process_document.initialize_file_steps") as mock_init_steps,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_settings.enable_deduplication = False
        mock_settings.enable_text_quality_check = False
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_extract.delay = MagicMock()

        result = process_document.run(str(test_pdf))

        assert result["status"] == "Text extracted locally"
        assert "file_id" in result

        # initialize_file_steps must have been called exactly once with the new file's ID
        mock_init_steps.assert_called_once()
        called_file_id = mock_init_steps.call_args[0][1]
        assert called_file_id == result["file_id"]


# ---------------------------------------------------------------------------
# _get_pipeline_ocr_language helper
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.requires_db
def test_apply_pre_processing_routing_assigns_matching_profile(db_session):
    """Pre-processing routing stores the matched profile and provenance."""
    from app.models import Pipeline, PipelineRoutingRule
    from app.tasks.process_document import _apply_pre_processing_routing

    pipeline = Pipeline(owner_id="user1", name="Invoice Profile", is_default=False, is_active=True)
    db_session.add(pipeline)
    db_session.commit()

    rule = PipelineRoutingRule(
        owner_id="user1",
        name="Invoice Filename",
        position=0,
        field="filename",
        operator="contains",
        value="invoice",
        target_pipeline_id=pipeline.id,
        is_active=True,
    )
    db_session.add(rule)
    db_session.commit()

    file_record = FileRecord(
        owner_id="user1",
        filehash="route123",
        original_filename="invoice-2026.pdf",
        local_filename="/tmp/invoice-2026.pdf",
        file_size=1024,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    _apply_pre_processing_routing(db_session, file_record, owner_id="user1", task_id="test-task")

    assert file_record.pipeline_id == pipeline.id
    assert file_record.pipeline_assignment_source == "routing_rule"
    assert file_record.pipeline_routing_rule_id == rule.id
    assert "Invoice Filename" in file_record.pipeline_assignment_reason


@pytest.mark.unit
@pytest.mark.requires_db
def test_apply_pre_processing_routing_records_default_fallback(db_session):
    """When no pre-processing rule matches, the default fallback reason is stored."""
    from app.tasks.process_document import _apply_pre_processing_routing

    file_record = FileRecord(
        owner_id="user1",
        filehash="default123",
        original_filename="plain.pdf",
        local_filename="/tmp/plain.pdf",
        file_size=1024,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    _apply_pre_processing_routing(db_session, file_record, owner_id="user1", task_id="test-task")

    assert file_record.pipeline_id is None
    assert file_record.pipeline_assignment_source == "default"
    assert file_record.pipeline_routing_rule_id is None
    assert "No pre-processing routing rule matched" in file_record.pipeline_assignment_reason


@pytest.mark.unit
@pytest.mark.requires_db
def test_apply_pre_processing_routing_preserves_explicit_profile(db_session):
    """Existing file-level profile assignments are not overwritten by routing."""
    from app.models import Pipeline
    from app.tasks.process_document import _apply_pre_processing_routing

    pipeline = Pipeline(owner_id="user1", name="Manual Profile", is_default=False, is_active=True)
    db_session.add(pipeline)
    db_session.commit()

    file_record = FileRecord(
        owner_id="user1",
        filehash="manual123",
        original_filename="invoice.pdf",
        local_filename="/tmp/invoice.pdf",
        file_size=1024,
        mime_type="application/pdf",
        is_duplicate=False,
        pipeline_id=pipeline.id,
    )
    db_session.add(file_record)
    db_session.commit()

    _apply_pre_processing_routing(db_session, file_record, owner_id="user1", task_id="test-task")

    assert file_record.pipeline_id == pipeline.id
    assert file_record.pipeline_assignment_source == "manual"
    assert file_record.pipeline_routing_rule_id is None


@pytest.mark.unit
@pytest.mark.requires_db
def test_get_pipeline_ocr_language_returns_none_when_no_pipeline(db_session):
    """Returns None when no pipeline exists in the database."""
    from app.tasks.process_document import _get_pipeline_ocr_language

    # FileRecord with no pipeline_id
    file_record = FileRecord(
        filehash="abc123",
        original_filename="test.pdf",
        local_filename="/tmp/test.pdf",
        file_size=1024,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    result = _get_pipeline_ocr_language(db_session, file_record, owner_id=None)
    assert result is None


@pytest.mark.unit
@pytest.mark.requires_db
def test_get_pipeline_ocr_language_returns_language_from_system_default(db_session):
    """Returns ocr_language from the system default pipeline's OCR step config."""
    import json

    from app.models import Pipeline, PipelineStep
    from app.tasks.process_document import _get_pipeline_ocr_language

    # Create system default pipeline with OCR step configured to "deu"
    pipeline = Pipeline(
        owner_id=None,
        name="System Default",
        is_default=True,
        is_active=True,
    )
    db_session.add(pipeline)
    db_session.commit()

    ocr_step = PipelineStep(
        pipeline_id=pipeline.id,
        position=0,
        step_type="ocr",
        config=json.dumps({"force_cloud_ocr": False, "ocr_language": "deu"}),
        enabled=True,
    )
    db_session.add(ocr_step)
    db_session.commit()

    file_record = FileRecord(
        filehash="def456",
        original_filename="doc.pdf",
        local_filename="/tmp/doc.pdf",
        file_size=512,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    result = _get_pipeline_ocr_language(db_session, file_record, owner_id=None)
    assert result == "deu"


@pytest.mark.unit
@pytest.mark.requires_db
def test_get_pipeline_ocr_config_returns_force_cloud_ocr(db_session):
    """Returns force_cloud_ocr from the selected profile OCR step config."""
    import json

    from app.models import Pipeline, PipelineStep
    from app.tasks.process_document import _get_pipeline_ocr_config

    pipeline = Pipeline(
        owner_id=None,
        name="Force OCR Profile",
        is_default=True,
        is_active=True,
    )
    db_session.add(pipeline)
    db_session.commit()

    ocr_step = PipelineStep(
        pipeline_id=pipeline.id,
        position=0,
        step_type="ocr",
        config=json.dumps({"force_cloud_ocr": True, "ocr_language": "eng"}),
        enabled=True,
    )
    db_session.add(ocr_step)
    db_session.commit()

    file_record = FileRecord(
        filehash="force123",
        original_filename="force.pdf",
        local_filename="/tmp/force.pdf",
        file_size=256,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    result = _get_pipeline_ocr_config(db_session, file_record, owner_id=None)
    assert result == {"ocr_language": "eng", "force_cloud_ocr": True}


@pytest.mark.unit
@pytest.mark.requires_db
def test_get_pipeline_ocr_config_logs_invalid_json(db_session, caplog):
    """Invalid OCR profile JSON is logged and falls back to default config."""
    import logging

    from app.models import Pipeline, PipelineStep
    from app.tasks.process_document import _get_pipeline_ocr_config

    pipeline = Pipeline(
        owner_id=None,
        name="Invalid OCR Profile",
        is_default=True,
        is_active=True,
    )
    db_session.add(pipeline)
    db_session.commit()

    ocr_step = PipelineStep(
        pipeline_id=pipeline.id,
        position=0,
        step_type="ocr",
        config="{not-json",
        enabled=True,
    )
    db_session.add(ocr_step)
    db_session.commit()

    file_record = FileRecord(
        filehash="invalid-json",
        original_filename="invalid.pdf",
        local_filename="/tmp/invalid.pdf",
        file_size=256,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    with caplog.at_level(logging.WARNING, logger="app.tasks.process_document"):
        result = _get_pipeline_ocr_config(db_session, file_record, owner_id=None)

    assert result == {"ocr_language": None, "force_cloud_ocr": False}
    assert "Invalid OCR processing-profile config JSON" in caplog.text
    assert f"step_id={ocr_step.id}" in caplog.text


@pytest.mark.unit
@pytest.mark.requires_db
def test_get_pipeline_ocr_config_logs_non_object_json(db_session, caplog):
    """OCR profile config must be a JSON object."""
    import logging

    from app.models import Pipeline, PipelineStep
    from app.tasks.process_document import _get_pipeline_ocr_config

    pipeline = Pipeline(
        owner_id=None,
        name="List OCR Profile",
        is_default=True,
        is_active=True,
    )
    db_session.add(pipeline)
    db_session.commit()

    ocr_step = PipelineStep(
        pipeline_id=pipeline.id,
        position=0,
        step_type="ocr",
        config='["eng"]',
        enabled=True,
    )
    db_session.add(ocr_step)
    db_session.commit()

    file_record = FileRecord(
        filehash="list-json",
        original_filename="list.pdf",
        local_filename="/tmp/list.pdf",
        file_size=256,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    with caplog.at_level(logging.WARNING, logger="app.tasks.process_document"):
        result = _get_pipeline_ocr_config(db_session, file_record, owner_id=None)

    assert result == {"ocr_language": None, "force_cloud_ocr": False}
    assert "expected object, got list" in caplog.text


@pytest.mark.unit
@pytest.mark.requires_db
def test_get_pipeline_ocr_language_auto_returns_none(db_session):
    """Returns None when ocr_language is 'auto' (should use global settings)."""
    import json

    from app.models import Pipeline, PipelineStep
    from app.tasks.process_document import _get_pipeline_ocr_language

    pipeline = Pipeline(
        owner_id=None,
        name="Auto Lang Pipeline",
        is_default=True,
        is_active=True,
    )
    db_session.add(pipeline)
    db_session.commit()

    ocr_step = PipelineStep(
        pipeline_id=pipeline.id,
        position=0,
        step_type="ocr",
        config=json.dumps({"ocr_language": "auto"}),
        enabled=True,
    )
    db_session.add(ocr_step)
    db_session.commit()

    file_record = FileRecord(
        filehash="ghi789",
        original_filename="auto.pdf",
        local_filename="/tmp/auto.pdf",
        file_size=128,
        mime_type="application/pdf",
        is_duplicate=False,
    )
    db_session.add(file_record)
    db_session.commit()

    result = _get_pipeline_ocr_language(db_session, file_record, owner_id=None)
    assert result is None


@pytest.mark.unit
@pytest.mark.requires_db
def test_get_pipeline_ocr_language_explicit_pipeline_takes_priority(db_session):
    """Explicit pipeline_id on file takes priority over system default pipeline."""
    import json

    from app.models import Pipeline, PipelineStep
    from app.tasks.process_document import _get_pipeline_ocr_language

    # System default pipeline with "eng"
    sys_pipeline = Pipeline(
        owner_id=None,
        name="System Default",
        is_default=True,
        is_active=True,
    )
    db_session.add(sys_pipeline)
    db_session.commit()

    sys_step = PipelineStep(
        pipeline_id=sys_pipeline.id,
        position=0,
        step_type="ocr",
        config=json.dumps({"ocr_language": "eng"}),
        enabled=True,
    )
    db_session.add(sys_step)
    db_session.commit()

    # Explicit pipeline with "fra"
    explicit_pipeline = Pipeline(
        owner_id="user1",
        name="French Pipeline",
        is_default=False,
        is_active=True,
    )
    db_session.add(explicit_pipeline)
    db_session.commit()

    explicit_step = PipelineStep(
        pipeline_id=explicit_pipeline.id,
        position=0,
        step_type="ocr",
        config=json.dumps({"ocr_language": "fra"}),
        enabled=True,
    )
    db_session.add(explicit_step)
    db_session.commit()

    file_record = FileRecord(
        filehash="jkl012",
        original_filename="french.pdf",
        local_filename="/tmp/french.pdf",
        file_size=256,
        mime_type="application/pdf",
        is_duplicate=False,
        pipeline_id=explicit_pipeline.id,
    )
    db_session.add(file_record)
    db_session.commit()

    result = _get_pipeline_ocr_language(db_session, file_record, owner_id="user1")
    assert result == "fra"


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_dispatches_routed_webhook(db_session, tmp_path):
    """The task dispatches routing details after a routing-rule assignment."""
    test_pdf = tmp_path / "routed.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with test_pdf.open("wb") as output:
        writer.write(output)

    def assign_route(_db, record, _owner_id, _task_id):
        record.pipeline_assignment_source = "routing_rule"
        record.pipeline_id = 7
        record.pipeline_routing_rule_id = 3
        record.pipeline_assignment_reason = "Matched invoices"

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.initialize_file_steps"),
        patch("app.tasks.process_document._apply_pre_processing_routing", side_effect=assign_route),
        patch(
            "app.tasks.process_document._get_pipeline_ocr_config",
            return_value={"ocr_language": None, "force_cloud_ocr": False},
        ),
        patch("app.tasks.process_document._dispatch_routed_webhook") as mock_dispatch,
        patch("app.tasks.process_document.process_with_ocr") as mock_ocr,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_settings.enable_deduplication = False
        mock_settings.enable_text_quality_check = False
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None
        mock_ocr.delay = MagicMock()

        result = process_document.run(str(test_pdf))

    assert result["status"] == "Queued for OCR"
    mock_dispatch.assert_called_once()
    routed_record, task_id = mock_dispatch.call_args.args
    assert routed_record.pipeline_assignment_source == "routing_rule"
    assert task_id is None  # Direct .run() calls have no Celery request context.


@pytest.mark.unit
@pytest.mark.requires_db
class TestRedeliveryAfterWorkerLoss:
    """A task delivered again after its server was lost finishes its own document (#902)."""

    @staticmethod
    def _run(db_session, tmp_path, source, *, redelivered, fail=False, **settings):
        """Run the task with one Celery id, as the broker does when it delivers it again."""
        dispatch = MagicMock(side_effect=RuntimeError("server lost") if fail else None)
        with (
            patch("app.tasks.process_document.SessionLocal", return_value=nullcontext(db_session)),
            patch.multiple("app.tasks.process_document.settings", workdir=str(tmp_path / "work"), **settings),
            patch("app.tasks.process_document.log_task_progress"),
            patch("app.tasks.process_document._read_document_pdf", return_value="Some text"),
            patch("app.tasks.process_document.extract_metadata_with_gpt.delay", dispatch),
        ):
            process_document.push_request(id="task-1", delivery_info={"redelivered": redelivered}, retries=0)
            try:
                if not fail:
                    return process_document.run(str(source), "letter.pdf")
                with pytest.raises(RuntimeError, match="server lost"):
                    process_document.run(str(source), "letter.pdf")
            finally:
                process_document.pop_request()

    @pytest.fixture
    def source(self, tmp_path):
        writer = pypdf.PdfWriter()
        writer.add_blank_page(width=200, height=200)
        path = tmp_path / "work" / "letter.pdf"
        path.parent.mkdir()
        writer.write(path)
        return path

    OPTIONS = {"enable_deduplication": True, "enable_text_quality_check": False, "split_on_ingest_enabled": False}

    def test_the_interrupted_record_is_finished(self, db_session, tmp_path, source):
        self._run(db_session, tmp_path, source, redelivered=False, fail=True, **self.OPTIONS)
        first = db_session.query(FileRecord).one()
        original = first.original_file_path

        result = self._run(db_session, tmp_path, source, redelivered=True, **self.OPTIONS)

        record = db_session.query(FileRecord).one()
        assert result == {**result, "file_id": record.id, "status": "Text extracted locally"}
        assert record.is_duplicate is False
        assert record.original_file_path == original
        assert len(list((tmp_path / "work" / "original").iterdir())) == 1

    def test_the_original_is_saved_when_the_first_attempt_did_not_get_that_far(self, db_session, tmp_path, source):
        received = source.read_bytes()
        self._run(db_session, tmp_path, source, redelivered=False, fail=True, **self.OPTIONS)
        source.write_bytes(received)  # it goes only after the original is stored
        record = db_session.query(FileRecord).one()
        Path(record.original_file_path).unlink()
        record.original_file_path = None
        db_session.commit()

        self._run(db_session, tmp_path, source, redelivered=True, **self.OPTIONS)

        assert Path(db_session.query(FileRecord).one().original_file_path).is_file()

    def test_a_duplicate_is_recorded_once(self, db_session, tmp_path, source):
        received = source.read_bytes()
        self._run(db_session, tmp_path, source, redelivered=False, **self.OPTIONS)
        source.write_bytes(received)  # the same letter arrives a second time
        db_session.query(ProcessingLog).update({"task_id": "earlier-task"})
        db_session.commit()
        first = self._run(db_session, tmp_path, source, redelivered=False, **self.OPTIONS)

        again = self._run(db_session, tmp_path, source, redelivered=True, **self.OPTIONS)

        assert first["status"] == "duplicate_file"
        assert again == first
        assert db_session.query(FileRecord).count() == 2

    def test_the_same_file_sent_twice_is_still_a_duplicate(self, db_session, tmp_path, source):
        received = source.read_bytes()
        self._run(db_session, tmp_path, source, redelivered=False, **self.OPTIONS)
        source.write_bytes(received)  # the same letter arrives a second time
        db_session.query(ProcessingLog).update({"task_id": "earlier-task"})
        db_session.commit()

        result = self._run(db_session, tmp_path, source, redelivered=True, **self.OPTIONS)

        assert result["status"] == "duplicate_file"


@pytest.mark.unit
@pytest.mark.requires_db
@pytest.mark.parametrize("same_file", [True, False])
@pytest.mark.parametrize("stored_path", [None, "gone.pdf"])
def test_reprocessing_stores_a_missing_original(db_session, tmp_path, monkeypatch, same_file, stored_path):
    """An old record without an original gets one, but only from the identical file (#1914)."""
    from pypdf import PdfWriter

    from app.config import settings
    from app.utils import hash_file

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    source = tmp_path / "tmp" / "old-copy.pdf"
    source.parent.mkdir()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(source)
    stored_path = stored_path and str(tmp_path / "original" / stored_path)
    record = FileRecord(
        filehash=hash_file(source) if same_file else "0" * 64,
        original_filename="letter.pdf",
        local_filename=str(source),
        original_file_path=stored_path,
        file_size=source.stat().st_size,
        mime_type="application/pdf",
    )
    db_session.add(record)
    db_session.commit()
    file_id, expected = record.id, source.read_bytes()

    with (
        patch("app.tasks.process_document.SessionLocal") as sessions,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.process_with_ocr"),
        patch("app.tasks.process_document.clean_scan_pages"),
        patch("app.tasks.process_document.extract_metadata_with_gpt"),
    ):
        sessions.return_value.__enter__.return_value = db_session
        sessions.return_value.__exit__.return_value = None
        process_document.run(str(source), file_id=file_id)

    record = db_session.get(FileRecord, file_id)
    assert record.local_filename != str(source)  # the working copy, removed after processing
    stored = list((tmp_path / "original").glob("*"))
    if same_file:
        assert [str(path) for path in stored] == [record.original_file_path]
        assert stored[0].read_bytes() == expected
    else:
        assert stored == []
        assert record.original_file_path == stored_path
