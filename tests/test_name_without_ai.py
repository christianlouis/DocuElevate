"""Without AI a document keeps the name it arrived with."""

from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.models import FileRecord
from app.tasks.embed_metadata_into_pdf import _name_from_upload, embed_metadata_into_pdf

UUID_NAME = "78efe3fd-bb3b-4b47-94c9-f1f92f694b50.pdf"
MODULE = "app.tasks.embed_metadata_into_pdf"


@pytest.fixture()
def record(db_session: Session, tmp_path: Path) -> FileRecord:
    """A stored upload whose working copy has a generated name."""
    from fpdf import FPDF

    path = tmp_path / "tmp" / UUID_NAME
    path.parent.mkdir()
    pdf = FPDF()
    pdf.add_page()
    pdf.output(str(path))
    row = FileRecord(
        filehash="name-without-ai",
        original_filename="Electricity bill.pdf",
        local_filename=str(path),
        file_size=path.stat().st_size,
        mime_type="application/pdf",
    )
    db_session.add(row)
    db_session.commit()
    return row


@pytest.mark.unit
@pytest.mark.parametrize(
    ("metadata", "expected"),
    [({}, "Electricity bill.pdf"), ({"filename": "2026-12-01_Bill"}, "2026-12-01_Bill.pdf")],
)
def test_processed_file_name(
    record: FileRecord, db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata, expected
) -> None:
    """The upload's name is only the fallback; a name the AI suggested still wins."""
    monkeypatch.setattr("app.config.settings.workdir", str(tmp_path))
    with (
        patch(f"{MODULE}.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch(f"{MODULE}.log_task_progress"),
        patch(f"{MODULE}._dispatch_metadata_updated_webhook"),
        patch("app.utils.meilisearch_client.index_document"),
        patch(f"{MODULE}.finalize_document_storage.delay"),
    ):
        embed_metadata_into_pdf.__wrapped__(record.local_filename, "text", metadata, record.id)
    db_session.refresh(record)
    assert Path(record.processed_file_path).name == expected


@pytest.mark.unit
def test_only_generated_names_are_replaced(record: FileRecord, db_session: Session) -> None:
    """A working copy with a real name keeps it, and an unknown document keeps its UUID."""
    with patch(f"{MODULE}.SessionLocal", sessionmaker(bind=db_session.get_bind())):
        assert _name_from_upload("letter.pdf", record.id) == "letter.pdf"
        assert _name_from_upload(UUID_NAME, None) == UUID_NAME
        assert _name_from_upload(UUID_NAME, record.id + 1) == UUID_NAME
