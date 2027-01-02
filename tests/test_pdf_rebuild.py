"""Saving the pages of damaged PDFs: files that broke off, damaged page contents, and files that are no PDF."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import MagicMock, patch

import pikepdf
import pytest
from sqlalchemy.orm import Session

from app.models import FileProcessingStep, FileRecord, ProcessingLog
from app.services.pdf_damage import damage_of
from app.tasks.process_document import process_document
from app.utils import pdf_rebuild_worker as worker_script
from app.utils.pdf_repair import PdfRepair, PdfWithoutPagesError, repair_pdf, rescued_pages
from app.utils.pdf_security import EMPTY_PDF_ERROR_CODE, NOT_A_PDF_ERROR_CODE, is_not_a_pdf
from tests.test_mislabelled_pdf_processing import worker  # noqa: F401

pytestmark = pytest.mark.unit


def _pdf(pages: int, *, packed: bool = False, **save: object) -> bytes:
    """A PDF with "Page 1", "Page 2", …; *packed* puts all objects but streams into object streams."""
    pdf = pikepdf.new()
    font = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))  # fmt: skip
    for number in range(1, pages + 1):
        page = pdf.add_blank_page(page_size=(300, 300))
        page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
        page.Contents = pdf.make_stream(b"BT /F1 24 Tf 20 200 Td (Page %d) Tj ET " % number + b"% padding\n" * 30)
    out = io.BytesIO()
    mode = pikepdf.ObjectStreamMode.generate if packed else pikepdf.ObjectStreamMode.disable
    pdf.save(out, object_stream_mode=mode, compress_streams=False, **save)
    return out.getvalue()


def _without_tree(data: bytes) -> bytes:
    """Cut the file off before its cross-reference table and blank out catalogue and page tree."""
    data = data[: data.rindex(b"startxref")]
    data = data[: data.rindex(b"\nxref\n")] if b"\nxref\n" in data else data
    return data.replace(b"/Type /Catalog", b"/Type /Gone   ").replace(b"/Type /Pages", b"/Type /Gone ")


def _texts(pdf: pikepdf.Pdf) -> list[str]:
    return [page.Contents.read_bytes().split(b"(")[1].split(b")")[0].decode() for page in pdf.pages]


def test_rebuild_finds_pages_without_a_page_tree() -> None:
    pdf, pages, expected = worker_script.rebuild(_without_tree(_pdf(3)))
    assert (pages, expected, _texts(pdf)) == (3, None, ["Page 1", "Page 2", "Page 3"])


def test_rebuild_unpacks_object_streams() -> None:
    data = _pdf(3, packed=True)
    cut = data[: data.rindex(b"/XRef") - 40]
    pdf, pages, _expected = worker_script.rebuild(cut)
    assert pages == 3
    assert sorted(_texts(pdf)) == ["Page 1", "Page 2", "Page 3"]


def test_rebuild_reports_how_many_pages_are_lost() -> None:
    data = _pdf(8, linearize=True)
    pdf, pages, expected = worker_script.rebuild(data[: len(data) * 6 // 10])
    assert expected == 8
    assert 1 <= pages < 8
    assert _texts(pdf)[0] == "Page 1"


def test_page_whose_contents_are_lost_is_left_out() -> None:
    data = _without_tree(_pdf(2))
    last = data.rindex(b"/Contents ")
    data = data[:last] + b"/Contents 99999 0 R %" + data[last + 21 :]
    pdf, pages, _expected = worker_script.rebuild(data)
    assert (pages, _texts(pdf)) == (1, ["Page 1"])


@pytest.mark.parametrize("data", [b"", b"%PDF-1.4\n", b"%PDF-1.4\n1 0 obj\n<</Type/Catalog>>\nendobj\n", b"1 0 obj"])
def test_nothing_to_rebuild(data: bytes) -> None:
    with pytest.raises((worker_script.CannotRebuildError, pikepdf.PdfError)):
        worker_script.rebuild(data)


def test_encrypted_file_is_not_rebuilt() -> None:
    data = _pdf(1, encryption=pikepdf.Encryption(owner="o", user="u"))
    with pytest.raises(worker_script.CannotRebuildError):
        worker_script.rebuild(data)


def test_repair_runs_the_worker_and_reports_the_loss(tmp_path: Path) -> None:
    path = tmp_path / "broken-off.pdf"
    path.write_bytes(_without_tree(_pdf(3)))
    with patch("app.utils.pdf_repair._repair_with_ghostscript", return_value=False):
        repair = repair_pdf(str(path))
    assert repair == PdfRepair("rebuild", 3, None)
    assert repair.incomplete and rescued_pages(repair.detail) == (3, None)
    with pikepdf.open(path) as pdf:
        assert len(pdf.pages) == 3
    assert [item.name for item in tmp_path.iterdir()] == [path.name]


def test_pdf_without_pages_does_not_become_a_blank_page(tmp_path: Path) -> None:
    path = tmp_path / "empty.pdf"
    pikepdf.new().save(path)
    before = path.read_bytes()
    with pytest.raises(PdfWithoutPagesError):
        repair_pdf(str(path))
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"<!doctype html><html></html>", True),
        (b"\x00\x05\x16\x07\x00\x02\x00\x00", True),
        (b"Hello", True),
        (b"", False),
        (b"junk\n%PDF-1.4", False),
        (b"JVBERi0xLjQ", False),
    ],
)
def test_is_not_a_pdf(tmp_path: Path, data: bytes, expected: bool) -> None:
    path = tmp_path / "x.pdf"
    path.write_bytes(data)
    assert is_not_a_pdf(str(path)) is expected


@pytest.mark.parametrize("forced", [False, True])
def test_web_page_and_empty_pdf_are_named(worker: MagicMock, tmp_path: Path, forced: bool) -> None:  # noqa: F811
    page = tmp_path / "page.pdf"
    page.write_bytes(b"<!doctype html><html><body>Please sign in</body></html>")
    assert process_document.run(str(page), force_cloud_ocr=forced)["error_code"] == NOT_A_PDF_ERROR_CODE
    empty = tmp_path / "empty.pdf"
    pikepdf.new().save(empty)
    assert process_document.run(str(empty), force_cloud_ocr=forced)["error_code"] == EMPTY_PDF_ERROR_CODE
    worker.ocr.assert_not_called()


@pytest.mark.parametrize(("text", "task"), [("Invoice 42, due on Friday", "extract"), ("", "ocr")])
def test_damaged_page_contents_do_not_stop_the_document(
    worker: MagicMock,  # noqa: F811
    tmp_path: Path,
    text: str,
    task: str,
) -> None:
    """pypdf gives up on a broken operator; a PDF viewer still shows the page."""
    source = tmp_path / "letter.pdf"
    source.write_bytes(_pdf(1).replace(b"(Page 1) Tj", b"Tj)  0) Tj "))
    with patch("app.tasks.process_document._extract_text_with_poppler", return_value=text or None):
        result = process_document.run(str(source))
    assert "error" not in result
    getattr(worker, task).assert_called_once()
    worker.failure.assert_not_called()


def _record(db: Session, status: str, detail: str | None) -> FileRecord:
    record = FileRecord(filehash="h", original_filename="a.pdf", local_filename="a.pdf", file_size=1)
    db.add(record)
    db.flush()
    db.add(FileProcessingStep(file_id=record.id, step_name="repair_pdf", status=status))
    if detail:
        db.add(ProcessingLog(file_id=record.id, step_name="repair_pdf", status=status, detail=detail))
    db.commit()
    return record


@pytest.mark.requires_db
@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        ("warning", "repaired_rebuild:95/113", {"pages": 95, "expected": 113}),
        ("warning", "repaired_rebuild:3/0", {"pages": 3, "expected": None}),
        ("warning", None, {"pages": None, "expected": None}),
        ("success", "repaired_pikepdf", None),
    ],
)
def test_damage_of(db_session: Session, status: str, detail: str | None, expected: dict | None) -> None:
    assert damage_of(db_session, _record(db_session, status, detail)) == expected


@pytest.mark.requires_db
@pytest.mark.parametrize("path", ["/files/{}", "/files/{}/detail"])
def test_document_page_says_that_pages_are_missing(client, db_session: Session, path: str) -> None:
    record = _record(db_session, "warning", "repaired_rebuild:95/113")
    page = client.get(path.format(record.id))
    assert page.status_code == 200
    assert "95 of 113 pages could be saved" in page.text
