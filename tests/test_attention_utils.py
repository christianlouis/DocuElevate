"""Processing and delivery causes shared by the document list and work lists."""

import re
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models import FileProcessingStep, FileRecord
from app.utils.attention import (
    CAUSE_DAMAGED,
    CAUSE_MISSING_FILE,
    CAUSE_OTHER,
    CAUSE_PASSWORD,
    CAUSE_TOO_COMPLEX,
    CAUSE_WRONG_TYPE,
    DELIVERY_CAUSES,
    FAILURE_CAUSES,
    classify_delivery_failure,
    classify_failure,
    failure_details,
    failure_for_file,
)
from app.utils.pdf_security import (
    ENCRYPTED_PDF_MESSAGE,
    INVALID_PDF_MESSAGE,
    PAGE_TOO_LARGE_MESSAGE,
    PDF_PARSER_LIMIT_MESSAGE,
    XML_PDF_ERROR_CODE,
    XML_PDF_MESSAGE,
    ZIP_PDF_ERROR_CODE,
    ZIP_PDF_MESSAGE,
)


def test_cause_keys() -> None:
    """Keep the keys and their display order stable across consumers."""
    assert FAILURE_CAUSES == (
        CAUSE_PASSWORD,
        CAUSE_DAMAGED,
        CAUSE_WRONG_TYPE,
        CAUSE_TOO_COMPLEX,
        CAUSE_MISSING_FILE,
        CAUSE_OTHER,
    )
    assert FAILURE_CAUSES == ("password", "damaged", "wrong_type", "too_complex", "missing_file", "other")
    assert DELIVERY_CAUSES == ("too_large", "sign_in", "unreachable", "other", "gone")


@pytest.mark.parametrize(
    ("message", "cause"),
    [
        (ENCRYPTED_PDF_MESSAGE, "password"),
        (INVALID_PDF_MESSAGE, "damaged"),
        (ZIP_PDF_MESSAGE, "wrong_type"),
        (XML_PDF_MESSAGE, "wrong_type"),
        (ZIP_PDF_ERROR_CODE, "wrong_type"),
        (XML_PDF_ERROR_CODE, "wrong_type"),
        ("zip_payload", "wrong_type"),
        (PDF_PARSER_LIMIT_MESSAGE, "too_complex"),
        (PAGE_TOO_LARGE_MESSAGE, "too_complex"),
        ("Input is PASSWORD-PROTECTED.", "password"),
        ("This PDF requires a password.", "password"),
        ("Password required!", "password"),
        ("Error: ENCRYPTED_PDF", "password"),
        ("Hit parser safety limit.", "too_complex"),
        ("Error: pdf_parser_limit", "too_complex"),
        ("Incomplete or malformed stream", "damaged"),
        ("invalid_pdf_stream", "damaged"),
        ("html_or_xml_payload", "damaged"),
        ("mime_wrapped_payload", "damaged"),
        ("base64_encoded_pdf", "damaged"),
        ("File not found.", "missing_file"),
        ("No such file or directory", "missing_file"),
        ("pdf_not_found", "missing_file"),
        (None, "other"),
        ("", "other"),
        ("Worker stopped", "other"),
    ],
)
def test_classify_failure(message: str | None, cause: str) -> None:
    """Recognize each processing marker and the messages emitted by the PDF reader."""
    assert classify_failure(message) == cause


@pytest.mark.parametrize(
    ("message", "cause"),
    [
        ("File exceeds quota", "too_large"),
        ("Payload TOO LARGE", "too_large"),
        ("Size limit reached", "too_large"),
        ("Upload limit reached", "too_large"),
        ("HTTP 413", "too_large"),
        ("Unauthorized", "sign_in"),
        ("HTTP 401", "sign_in"),
        ("HTTP 403", "sign_in"),
        ("invalid_grant", "sign_in"),
        ("Bad token", "sign_in"),
        ("Authentication failed", "sign_in"),
        ("Bad credentials", "sign_in"),
        ("Session expired", "sign_in"),
        ("Request timed out", "unreachable"),
        ("ReadTimeout", "unreachable"),
        ("Connection lost", "unreachable"),
        ("Host unreachable", "unreachable"),
        ("Name or service not known", "unreachable"),
        ("DNS error", "unreachable"),
        ("Request refused", "unreachable"),
        ("HTTP 502", "unreachable"),
        ("HTTP 503", "unreachable"),
        ("HTTP 504", "unreachable"),
        (None, "other"),
        ("", "other"),
        ("Worker stopped", "other"),
    ],
)
def test_classify_delivery_failure(message: str | None, cause: str) -> None:
    """Recognize each delivery marker independently."""
    assert classify_delivery_failure(message) == cause


def _file(file_id: int) -> FileRecord:
    return FileRecord(id=file_id, filehash=f"hash-{file_id}", local_filename=f"{file_id}.pdf", file_size=100)


def _failure(file_id: int, step: str, message: str | None, minute: int) -> FileProcessingStep:
    return FileProcessingStep(
        file_id=file_id,
        step_name=step,
        status="failure",
        error_message=message,
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minute),
    )


def test_failure_details(db_session: Session) -> None:
    """Fetch only requested, failed processing steps and prefer the newest known cause."""
    db_session.add_all(_file(i) for i in range(1, 6))
    db_session.flush()
    db_session.add_all(
        [
            _failure(1, "read_pdf", ENCRYPTED_PDF_MESSAGE, 2),
            _failure(1, "process_document", "Worker stopped", 3),
            _failure(1, "check_pdf", INVALID_PDF_MESSAGE, 1),
            _failure(2, "upload_to_dropbox", "File not found", 1),
            FileProcessingStep(file_id=3, step_name="read_pdf", status="success"),
            _failure(4, "read_pdf", None, 2),
            _failure(4, "process_document", "Worker stopped", 1),
            _failure(5, "read_pdf", "Outside requested IDs", 1),
        ]
    )
    db_session.flush()

    connection = db_session.connection()
    executed = Mock()
    event.listen(connection, "before_cursor_execute", executed)
    try:
        details = failure_details(db_session, [1, 2, 3, 4])
    finally:
        event.remove(connection, "before_cursor_execute", executed)
    executed.assert_called_once()
    assert details == {
        1: {"step": "read_pdf", "error": ENCRYPTED_PDF_MESSAGE, "cause": "password"},
        4: {"step": "read_pdf", "error": "", "cause": "other"},
    }
    assert failure_details(db_session, []) == {}
    assert failure_for_file(db_session, 1) == details[1]
    assert failure_for_file(db_session, 2) is None


def test_files_tooltip(client: TestClient, db_session: Session) -> None:
    """Keep the specific step and its error visible in the document list tooltip."""
    db_session.add(_file(1))
    db_session.flush()
    db_session.add_all(
        [
            _failure(1, "check_text", "Password required", 1),
            _failure(1, "process_document", "Worker stopped", 2),
        ]
    )
    db_session.commit()
    response = client.get("/files")
    assert response.status_code == 200
    assert re.search(r'role="tooltip"[^>]*>[^<]*check text \(Password required\)', response.text)
