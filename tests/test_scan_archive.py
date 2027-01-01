"""Synthetic scan archive tests. No network calls, real data or external model."""

import json
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import (
    FileRecord,
    FileShare,
    IntegrationDirection,
    TribeMembership,
    TribeSettings,
    UserIntegration,
    UserProfile,
)
from app.tasks.process_with_ocr import process_with_ocr
from app.utils import scan_archive, scan_archive_correction
from app.utils.ai_consent import ai_blocked_scope, ai_owner_scope
from app.utils.ocr_provider import OCRResult, TesseractOCRProvider
from app.utils.scan_archive_writer import FONT, Page, Word, apply_corrections, page_text, parse_tsv, write_candidate
from tests.pdf_text_modes import INVISIBLE, modes_of_strings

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
        assert modes_of_strings(operators) == [INVISIBLE] * 5
        strings = [args[0].original_bytes for args, op in operators if op == b"Tj"]
        assert [part.count(b"\x00 ") for part in strings] == [1, 1, 1, 1, 0]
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


@pytest.fixture
def correction_provider(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Keep the request entirely local and use synthetic, sparse model suggestions."""
    monkeypatch.setattr(settings, "scan_archive_ai_correction_enabled", True)
    monkeypatch.setattr(settings, "ai_processing_default_enabled", True)
    provider = Mock()
    provider.chat_completion.return_value = json.dumps({"corrections": [{"id": 1, "text": CORRECTED}]})
    monkeypatch.setattr(scan_archive_correction, "get_ai_provider", lambda: provider)
    monkeypatch.setattr(scan_archive_correction, "is_ai_provider_configured", lambda: True)
    return provider


@requires_font
def test_single_tesseract_correction_only_changes_archive(
    document: FileRecord, db_session: Session, correction_provider: Mock
) -> None:
    with patch.object(scan_archive, "subprocess", _validators(CORRECTED)):
        _run(document).assert_called_once()
    call = correction_provider.chat_completion
    call.assert_called_once()
    kwargs = call.call_args.kwargs
    assert 0 < kwargs["timeout"] <= 20
    assert kwargs["model"] == (settings.ai_model or settings.openai_model)
    assert json.loads(kwargs["messages"][1]["content"]) == [{"id": 1, "text": TEXT}]
    db_session.refresh(document)
    assert PdfReader(document.scan_archive_path).pages[0].extract_text() == CORRECTED


def test_archive_correction_respects_owner_provider_and_budget(document: FileRecord, correction_provider: Mock) -> None:
    capture = scan_archive.begin_scan_archive(document.id, document.local_filename)
    assert capture
    try:
        capture.capture(Image.new("RGB", (500, 60)), TEXT, _tsv())
        with (
            patch("app.utils.user_ai.effective_ai_config", return_value={"source": "own"}) as own,
            patch.object(scan_archive_correction, "build_user_provider", return_value=correction_provider) as build,
            patch.object(scan_archive_correction, "get_ai_provider") as default,
        ):
            assert page_text(capture._correct_ocr()[0]) == CORRECTED
            assert own.call_args.args[0] == document.owner_id
            assert own.call_args.kwargs["tribe_id"] == document.tribe_id
            build.assert_called_once_with({"source": "own"})
            default.assert_not_called()
            with ai_owner_scope("other"):
                assert capture._correct_ocr() is capture.pages
            capture.deadline = time.monotonic() + 10
            assert capture._correct_ocr() is capture.pages
            correction_provider.chat_completion.assert_called_once()
    finally:
        capture.close()


@pytest.mark.parametrize("owner", [None, "", "  "])
def test_unowned_scan_never_sends_text_even_in_single_user_mode(
    document: FileRecord,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    owner: str | None,
    correction_provider: Mock,
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    document.owner_id = owner
    db_session.commit()
    with ai_owner_scope(owner):
        capture = scan_archive.ScanArchive(document)
        try:
            capture.capture(Image.new("RGB", (500, 60)), TEXT, _tsv())
            assert capture._correct_ocr() is capture.pages
        finally:
            capture.close()
    correction_provider.chat_completion.assert_not_called()


@pytest.mark.parametrize("adapter", ["openai", "litellm"])
def test_archive_provider_passes_deadline_and_disables_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str
) -> None:
    from app.utils.ai_provider import LiteLLMProvider, OpenAIProvider

    page = Page(tmp_path / "synthetic.png", 500, 60, parse_tsv(_tsv(), 500, 60))
    llm = Mock()
    with patch("openai.OpenAI") as sdk, patch.dict(sys.modules, {"litellm": llm}):
        provider = OpenAIProvider("test-key") if adapter == "openai" else LiteLLMProvider()
        monkeypatch.setattr(scan_archive_correction, "get_ai_provider", lambda: provider)
        monkeypatch.setattr(scan_archive_correction, "is_ai_provider_configured", lambda: True)
        call = (
            sdk.return_value.with_options.return_value.chat.completions.create
            if adapter == "openai"
            else llm.completion
        )
        choice = Mock()
        choice.message.content = '{"corrections":[]}'
        call.return_value.choices = [choice]
        assert scan_archive_correction.correct_pages([page], None, time.monotonic() + 10) == [page]
        call.assert_called_once()
        options = call.call_args.kwargs
        assert 0 < options["timeout"] <= 10
        if adapter == "openai":
            sdk.return_value.with_options.assert_called_once_with(max_retries=0)
            assert options["max_completion_tokens"] == 1450
        else:
            assert options["max_retries"] == options["num_retries"] == 0
            assert options["max_tokens"] == 1450


@requires_font
@pytest.mark.parametrize("reason", ["disabled", "blocked", "account", "source", "tribe", "locked", "merge", "pending"])
def test_no_new_request_unless_permitted(
    document: FileRecord,
    db_session: Session,
    correction_provider: Mock,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    if reason == "disabled":
        monkeypatch.setattr(settings, "scan_archive_ai_correction_enabled", False)
    elif reason == "account":
        db_session.add(UserProfile(user_id="owner", ai_processing_enabled=False))
    elif reason in {"source", "tribe"}:
        config: dict = {"ai_processing": False}
        if reason == "tribe":
            config = {"scope": "tribe", "tribe_id": "documents"}
            db_session.add(TribeSettings(tribe_id="documents", tribe_source_ai_policy="all_consent"))
            db_session.add(TribeMembership(user_id="other", tenant_id="test", tribe_id="documents"))
            db_session.add(UserProfile(user_id="other", ai_processing_enabled=False))
        source = UserIntegration(
            owner_id="owner",
            direction=IntegrationDirection.SOURCE,
            integration_type="IMAP",
            name="Synthetic",
            config=json.dumps(config),
        )
        db_session.add(source)
        db_session.flush()
        document.source_integration_id = source.id
    elif reason == "locked":
        document.ai_source_locked = True
    elif reason == "pending":
        document.tribe_intake = True
        document.assignment_pending = True
    db_session.commit()
    expected = CORRECTED if reason == "merge" else TEXT
    with ai_blocked_scope(reason == "blocked"), patch.object(scan_archive, "subprocess", _validators(expected)):
        _run(document, merged=reason == "merge")
    correction_provider.chat_completion.assert_not_called()
    db_session.refresh(document)
    assert PdfReader(document.scan_archive_path).pages[0].extract_text() == expected


@requires_font
@pytest.mark.parametrize(
    "response",
    [
        TimeoutError("private response"),
        "private response",
        '{"corrections":[{"id":true,"text":"invalid"}]}',
        '{"corrections":[{"id":99,"text":"invalid"}]}',
        '{"corrections":[{"id":1,"text":"changed"},{"id":1,"text":"again"}]}',
        json.dumps({"corrections": [{"id": 1, "text": CORRECTED.replace("42", "43")}]}),
        json.dumps({"corrections": [{"id": 1, "text": CORRECTED.replace("Öl", "Öle")}]}),
        json.dumps({"corrections": [{"id": 1, "text": "Öl mit Prüfung 42 €"}]}),
    ],
)
def test_invalid_or_late_suggestions_preserve_original_ocr(
    document: FileRecord,
    db_session: Session,
    correction_provider: Mock,
    caplog: pytest.LogCaptureFixture,
    response: str | Exception,
) -> None:
    if isinstance(response, Exception):
        correction_provider.chat_completion.side_effect = response
    else:
        correction_provider.chat_completion.return_value = response
    with patch.object(scan_archive, "subprocess", _validators()):
        _run(document)
    correction_provider.chat_completion.assert_called_once()
    assert "private response" not in caplog.text
    db_session.refresh(document)
    assert PdfReader(document.scan_archive_path).pages[0].extract_text() == TEXT


@requires_font
def test_spacing_correction_keeps_line_order_positions_and_literal_spaces(
    tmp_path: Path, correction_provider: Mock
) -> None:
    image = tmp_path / "synthetic.png"
    Image.new("RGB", (500, 140), "white").save(image)
    lines = (
        (Word("Nr.42", 12, 8, 63, 24),),
        (Word("mitdem", 12, 50, 80, 68), Word("b", 88, 50, 98, 68), Word("itte", 100, 50, 139, 68)),
        (Word("b", 12, 90, 22, 105), Word("itte", 278, 90, 312, 105)),
    )
    page = Page(image, 500, 140, lines)
    correction_provider.chat_completion.return_value = json.dumps(
        {"corrections": [{"id": 2, "text": "mit dem bitte"}, {"id": 3, "text": "bitte"}]}
    )
    pages = scan_archive_correction.correct_pages([page], None, time.monotonic() + 10)
    a, b, joined = pages[0].lines[1]
    assert a.left == 12 and a.right < b.left and b.right == 80
    assert joined == Word("bitte", 88, 50, 139, 68)
    assert pages[0].lines[0] == lines[0] and pages[0].lines[2] == lines[2]
    assert page_text(pages[0]) == "Nr.42\nmit dem bitte\nb itte"
    candidate = tmp_path / "spaced.pdf"
    write_candidate(pages, candidate)
    pdf_page = PdfReader(candidate).pages[0]
    assert pdf_page.extract_text() == page_text(pages[0])
    strings = [args[0].original_bytes for args, op in pdf_page.get_contents().operations if op == b"Tj"]
    assert [part.count(b"\x00 ") for part in strings] == [0, 2, 0, 1, 0]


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
