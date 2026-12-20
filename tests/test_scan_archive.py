"""Synthetic scan archive tests. No network calls, real data or external model."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileRecord, FileShare, TribeMembership
from app.tasks.process_with_ocr import process_with_ocr
from app.utils import scan_archive
from app.utils.ai_consent import ai_blocked_scope, ai_owner_scope
from app.utils.ocr_provider import OCRResult, TesseractOCRProvider
from app.utils.scan_archive_writer import FONT, Page, Word, apply_corrections, page_text, parse_tsv, write_candidate

TEXT = "Prüfung rnit Öl 42 €"
CORRECTED = "Prüfung mit Öl 42 €"
VALID = (
    b'<report><jobs><job><validationReport jobEndStatus="normal" profileName="PDF/A-2u validation profile" '
    b'isCompliant="true"/></job></jobs></report>'
)
TASK = "app.tasks.process_with_ocr."
requires_font = pytest.mark.skipif(not FONT.is_file(), reason="fonts-dejavu-core required")


def _tsv(text: str = TEXT) -> str:
    return "\n".join(f"5\t1\t1\t1\t1\t{i}\t{i * 80}\t10\t60\t21\t95\t{word}" for i, word in enumerate(text.split(), 1))


def test_corrections_preserve_geometry_and_reject_changed_values(tmp_path: Path) -> None:
    """A suggested line can fix a known confusion but never a changed amount or name."""
    page = Page(tmp_path / "synthetic.png", 500, 60, parse_tsv(_tsv(), 500, 60))
    corrected = apply_corrections([page], CORRECTED)
    assert page_text(corrected[0]) == CORRECTED
    assert corrected[0].lines[0][1].left == page.lines[0][1].left
    assert page_text(page) == TEXT
    for unsafe in ("Prüfung mit Öl 43 €", "Prüfer mit Öl 42 €", "Prüfung mit Öl\n42 €", "mit Öl 42 €"):
        assert apply_corrections([page], unsafe) == [page]
    for malformed in ("", _tsv().replace("\t60\t", "\t999\t"), _tsv().replace("rnit", "two words")):
        with pytest.raises(ValueError):
            parse_tsv(malformed, 500, 60)


@requires_font
def test_overlay_has_real_spaces_unicode_and_invisible_glyphs(tmp_path: Path) -> None:
    """Check the text operators as well as a reader, which might infer missing spaces."""
    image = tmp_path / "synthetic.png"
    Image.new("RGB", (500, 60), "white").save(image)
    page = Page(image, 500, 60, parse_tsv(_tsv(), 500, 60))
    candidate = tmp_path / "test.pdf"
    write_candidate([page, page], candidate)
    pdf = PdfReader(candidate)
    assert len(pdf.pages) == 2
    for result in pdf.pages:
        assert result.extract_text() == TEXT
        operators = result.get_contents().operations
        assert [args[0] for args, op in operators if op == b"Tr"] == [3]
        strings = [args[0].original_bytes for args, op in operators if op == b"Tj"]
        assert len(strings) == 1 and strings[0].count(b"\x00 ") == 4
        font = result["/Resources"]["/Font"]["/F1"]
        assert "/ToUnicode" in font
        assert "/FontFile2" in font["/DescendantFonts"][0].get_object()["/FontDescriptor"]


@requires_font
def test_wide_columns_and_hyphenated_line_breaks(tmp_path: Path) -> None:
    """Keep the literal space between far-apart columns and the original line break."""
    image = tmp_path / "columns.png"
    Image.new("RGB", (1400, 600), "white").save(image)
    lines = (
        (Word("A", 20, 10, 50, 35), Word("B", 1230, 10, 1250, 35)),
        (Word("unter-", 20, 190, 130, 220),),
        (Word("brochen", 20, 280, 130, 310),),
    )
    candidate = tmp_path / "columns.pdf"
    write_candidate([Page(image, 1400, 600, lines)], candidate)
    page = PdfReader(candidate).pages[0]
    assert page.extract_text() == "A B\nunter-\nbrochen"
    strings = [args[0].original_bytes for args, op in page.get_contents().operations if op == b"Tj"]
    assert len(strings) == 4 and strings[0].endswith(b"\x00 ")


@pytest.fixture
def document(tmp_path: Path, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FileRecord]:
    """An owner, original, working copy and processed file with distinct identities."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "scan_archive_enabled", True)
    monkeypatch.setattr(settings, "ocr_embed_text_layer", False)
    monkeypatch.setattr(settings, "ocr_merge_strategy", "ai_merge")
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "owner"})
    original = tmp_path / "original.pdf"
    working = tmp_path / "tmp" / "scan.pdf"
    working.parent.mkdir()
    processed = tmp_path / "processed.pdf"
    for path in (original, working, processed):
        path.write_bytes(path.name.encode())
    record = FileRecord(
        filehash="synthetic",
        owner_id="owner",
        tenant_id="test",
        tribe_id="documents",
        original_filename=original.name,
        original_file_path=str(original),
        local_filename=str(working),
        processed_file_path=str(processed),
        file_size=original.stat().st_size,
    )
    db_session.add(record)
    db_session.add(TribeMembership(user_id="owner", tenant_id="test", tribe_id="documents"))
    db_session.commit()
    sessions = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr(scan_archive, "SessionLocal", sessions)
    monkeypatch.setattr(scan_archive, "shutil", Mock(which=lambda name: f"/bin/{name}"))
    with ai_owner_scope("owner"), patch(TASK + "SessionLocal", sessions):
        yield record


def _run(record: FileRecord, merged: bool = False, tsv: str | None = None) -> Mock:
    providers = [TesseractOCRProvider()]
    if merged:
        extra = Mock()
        extra.name = "second"
        extra.process.return_value = OCRResult(provider="second", text=CORRECTED)
        providers.append(extra)
    expected = CORRECTED if merged else TEXT
    with (
        patch(TASK + "get_ocr_providers", return_value=providers),
        patch(TASK + "check_text_quality", return_value=Mock(quality_score=90)),
        patch(TASK + "rotate_pdf_pages.delay") as rotate,
        patch(TASK + "log_task_progress"),
        patch(TASK + "merge_ocr_results", return_value=(expected, None, {})) as merge,
        patch("app.utils.ocr_language_manager.ensure_tesseract_languages", return_value=[]),
        patch("pdf2image.convert_from_path", side_effect=[[Image.new("RGB", (500, 60), "white")], []]),
        patch(
            "pytesseract.run_and_get_multiple_output", return_value=(TEXT, tsv if tsv is not None else _tsv())
        ) as ocr,
        patch("pytesseract.image_to_string", return_value=TEXT) as plain,
    ):
        result = process_with_ocr.run("scan.pdf", file_id=record.id)
    assert ocr.call_count + plain.call_count == 1
    assert merge.call_args.args[0][0].text == TEXT
    assert result["cleaned_text"] == expected
    assert result["searchable_pdf"] == record.local_filename
    assert rotate.call_args.args[1] == expected
    for path in (record.original_file_path, record.local_filename, record.processed_file_path):
        assert Path(path).read_bytes() == Path(path).name.encode()
    return ocr


def _validators(text: str = TEXT, xml: bytes = VALID) -> Mock:
    tools = Mock()
    tools.run.side_effect = [Mock(stdout=(text + "\n\f").encode()), Mock(stdout=xml)]
    return tools


@requires_font
@pytest.mark.parametrize("blocked", [True, False])
def test_pipeline_uses_only_allowed_merge_and_never_replaces_archive(
    db_session: Session, document: FileRecord, blocked: bool
) -> None:
    """Two engines can already have a merged suggestion. No extra AI is needed."""
    expected = TEXT if blocked else CORRECTED
    tools = _validators(expected)
    with ai_blocked_scope(blocked), patch.object(scan_archive, "subprocess", tools):
        _run(document, merged=True).assert_called_once()
    assert tools.run.call_args.args[0][1:5] == ["--format", "xml", "--flavour", "2u"]
    db_session.refresh(document)
    archive = scan_archive.archive_path(document)
    assert archive and PdfReader(archive).pages[0].extract_text() == expected
    before = archive.read_bytes()
    _run(document).assert_not_called()
    assert archive.read_bytes() == before


@requires_font
@pytest.mark.parametrize(
    ("text", "xml"),
    [
        (TEXT.replace(" ", ""), VALID),
        (TEXT, VALID.replace(b"true", b"false")),
        (TEXT, b"<broken>"),
        (TEXT, VALID.replace(b"2u", b"2b")),
    ],
)
def test_invalid_candidate_is_discarded(
    document: FileRecord, db_session: Session, tmp_path: Path, text: str, xml: bytes
) -> None:
    """A zero exit status alone is insufficient to publish a file."""
    with patch.object(scan_archive, "subprocess", _validators(text, xml)):
        _run(document).assert_called_once()
    db_session.refresh(document)
    assert not document.scan_archive_path
    assert not list((tmp_path / "pdfa" / "scan-2u").iterdir())


def test_no_capture_for_disabled_or_unavailable_tools_or_wrong_owner(
    document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ai_owner_scope("other"):
        _run(document).assert_not_called()
    monkeypatch.setattr(settings, "scan_archive_enabled", False)
    _run(document).assert_not_called()
    monkeypatch.setattr(settings, "scan_archive_enabled", True)
    with patch.object(scan_archive.shutil, "which", return_value=None):
        _run(document).assert_not_called()
    _run(document, tsv="").assert_called_once()
    assert not document.scan_archive_path


@requires_font
@pytest.mark.parametrize("mismatch", [False, True])
def test_combined_pass_reuses_positions_without_second_ocr(
    document: FileRecord, db_session: Session, mismatch: bool
) -> None:
    """Only reuse the recognized layer when the complete text agrees with its boxes."""
    words = "".join(
        f'<word xMin="{i * 20}" yMin="2.4" xMax="{i * 20 + 14}" yMax="7.2">{token}</word>'
        for i, token in enumerate(TEXT.split())
    )
    xhtml = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body><doc><page width="120" height="14.4">'
        f"<line>{words}</line></page></doc></body></html>"
    )
    tools = Mock()

    def run(cmd: list[str], **kwargs: object) -> Mock:
        if "-bbox-layout" in cmd:
            Path(cmd[-1]).write_text(xhtml, encoding="utf-8")
            return Mock()
        return Mock(stdout=VALID if "--flavour" in cmd else (TEXT + "\n\f").encode())

    tools.run.side_effect = run
    raw = TEXT.replace(" ", "   ") + " \n\n" + ("extra" if mismatch else "")
    with (
        patch.object(scan_archive, "subprocess", tools),
        patch(TASK + "get_ocr_providers", return_value=[TesseractOCRProvider()]),
        patch(TASK + "check_text_quality", return_value=Mock(quality_score=90)),
        patch(TASK + "rotate_pdf_pages.delay") as rotate,
        patch(TASK + "log_task_progress"),
        patch("pdf2image.convert_from_path", return_value=[Image.new("RGB", (500, 60), "white")]),
        patch.object(TesseractOCRProvider, "process") as recognize,
    ):
        process_with_ocr.run("scan.pdf", file_id=document.id, scan_text=raw, scan_embedding=True)
    recognize.assert_not_called()
    assert rotate.call_args.args[1] == raw
    db_session.refresh(document)
    archive = scan_archive.archive_path(document)
    if mismatch:
        assert not archive
        assert tools.run.call_count == 1
    else:
        assert archive and PdfReader(archive).pages[0].extract_text() == TEXT
        assert tools.run.call_count == 3


@requires_font
def test_spacing_and_timeout_failures_are_local(document: FileRecord, db_session: Session) -> None:
    """Unexpected whitespace or a hung validator cannot disturb ordinary OCR."""
    tools = _validators(TEXT.replace(" ", "  "))
    with patch.object(scan_archive, "subprocess", tools):
        _run(document)
    assert tools.run.call_count == 1
    tools.run.side_effect = [Mock(stdout=(TEXT + "\n\f").encode()), TimeoutError()]
    with patch.object(scan_archive, "subprocess", tools):
        _run(document)
    assert tools.run.call_count == 3
    db_session.refresh(document)
    assert not document.scan_archive_path


@requires_font
def test_stale_copy_and_failed_commit_do_not_leave_an_archive(
    document: FileRecord, db_session: Session, tmp_path: Path
) -> None:
    working = document.local_filename
    with patch.object(scan_archive, "subprocess", _validators()):
        capture = scan_archive.begin_scan_archive(document.id, working)
        assert capture
        capture.capture(Image.new("RGB", (500, 60)), TEXT, _tsv())
        document.local_filename = "new-run.pdf"
        db_session.commit()
        assert not capture.finish(None)
        capture.close()
    document.local_filename = working
    db_session.commit()
    with patch.object(scan_archive, "subprocess", _validators()), patch.object(Session, "commit", side_effect=OSError):
        _run(document).assert_called_once()
    db_session.refresh(document)
    assert not document.scan_archive_path
    assert not list((tmp_path / "pdfa" / "scan-2u").iterdir())


@requires_font
def test_owner_only_download_and_path_checks(
    client: TestClient, document: FileRecord, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a shared editor or an admin cannot read a different owner's archive."""
    url = f"/api/files/{document.id}/download?version=scan-archive"
    page = f"/files/{document.id}"
    assert client.get(url).status_code == 404
    assert url not in client.get(page).text
    with patch.object(scan_archive, "subprocess", _validators()):
        _run(document)
    db_session.refresh(document)
    result = client.get(url)
    assert result.status_code == 200 and result.content == Path(document.scan_archive_path).read_bytes()
    assert result.headers["cache-control"] == "private, no-store"
    assert url in client.get(page).text
    assert client.get(url.replace("scan-archive", "invalid")).status_code == 400
    from app.services.account_deletion import _safe_paths

    assert Path(document.scan_archive_path) in _safe_paths([document], settings.workdir)
    for role in ("editor", "viewer"):
        db_session.add(TribeMembership(user_id=role, tenant_id="test", tribe_id="another"))
        db_session.add(FileShare(file_id=document.id, owner_id="owner", shared_with_user_id=role, role=role))
        db_session.commit()
        user = {"sub": role, "is_admin": True}
        with patch("app.auth.get_current_user", return_value=user):
            assert client.get(url).status_code == 404
            assert url not in client.get(page).text
    archive = Path(document.scan_archive_path)
    document.scan_archive_path = document.original_file_path
    db_session.commit()
    assert client.get(url).status_code == 404
    document.scan_archive_path = str(archive)
    db_session.commit()
    archive.unlink()
    archive.symlink_to(document.original_file_path)
    assert client.get(url).status_code == 404
    assert url not in client.get(page).text
