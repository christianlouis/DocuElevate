"""Owner-only protection summaries from the existing PDF reader."""

from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pypdf
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import ProcessingLog
from app.tasks.process_document import process_document
from app.utils.pdf_security import (
    ENCRYPTED_PDF_ERROR_CODE,
    ENCRYPTED_PDF_MESSAGE,
    EncryptedPdfPasswordRequiredError,
    _protection_code,
    open_pdf_reader,
    protection_summary,
)

pytestmark = pytest.mark.integration


def _document(algorithm: str) -> BytesIO:
    buf = BytesIO()
    writer = pypdf.PdfWriter()
    writer.add_blank_page(220, 320)
    writer.encrypt("protected-synthetic-example", algorithm=algorithm)
    writer.write(buf)
    buf.seek(0)
    return buf


@pytest.mark.parametrize(
    ("algorithm", "cipher", "bits"),
    [("AES-128", "AES", 128), ("AES-256", "AES", 256), ("RC4-128", "RC4", 128), ("RC4-40", "RC4", 40)],
)
def test_protection_available_without_opening_pages(algorithm: str, cipher: str, bits: int):
    stream = _document(algorithm)
    before = stream.getvalue()
    with pytest.raises(EncryptedPdfPasswordRequiredError) as error:
        open_pdf_reader(stream)
    assert str(error.value) == ENCRYPTED_PDF_MESSAGE
    assert protection_summary(error.value.protection) == {"cipher": cipher, "bits": bits, "metadata_encrypted": True}
    assert stream.getvalue() == before


def test_conflicting_or_unsupported_protection_is_not_guessed():
    reader = pypdf.PdfReader(_document("AES-128"))
    declaration = reader.trailer["/Encrypt"]
    declaration[pypdf.generic.NameObject("/EncryptMetadata")] = pypdf.generic.BooleanObject(False)
    assert _protection_code(reader) == "AES-128-no"
    declaration[pypdf.generic.NameObject("/StrF")] = pypdf.generic.NameObject("/Identity")
    assert _protection_code(reader) is None
    assert _protection_code(pypdf.PdfReader(_document("AES-256-R5"))) == "AES-256-yes"
    assert protection_summary("unknown-profile") is None


@pytest.mark.parametrize("forced", [False, True])
def test_failure_saves_only_a_summary_and_does_not_change_the_task_result(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forced: bool
):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "split_on_ingest_enabled", False)
    source = tmp_path / "synthetic.pdf"
    source.write_bytes(_document("AES-256").getvalue())
    with (
        patch("app.tasks.process_document.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.process_with_ocr.delay") as ocr,
        patch("app.tasks.process_document.extract_metadata_with_gpt.delay") as extract,
    ):
        result = process_document.run(str(source), force_cloud_ocr=forced)
    assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
    assert result["error"] == ENCRYPTED_PDF_MESSAGE
    event = db_session.query(ProcessingLog).filter_by(file_id=result["file_id"], step_name="pdf_protection").one()
    assert event.detail == "AES-256-yes" and event.message is None
    assert "protected-synthetic-example" not in str(result) and event.detail not in str(result)
    ocr.assert_not_called()
    extract.assert_not_called()
