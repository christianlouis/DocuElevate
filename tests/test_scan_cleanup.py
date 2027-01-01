"""Scan geometry, OCR hand-off and shared resource limits."""

import json
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pdf2image import convert_from_path
from PIL import Image, ImageDraw, ImageFont, ImageStat
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.celery_app import celery
from app.config import settings
from app.models import FileRecord
from app.tasks.clean_scan_pages import clean_scan_pages
from app.tasks.process_document import process_document
from app.tasks.process_with_ocr import process_with_ocr
from app.tasks.rotate_pdf_pages import rotate_pdf_pages
from app.utils.delivery_status import PROCESSING_STATUS_STEPS
from app.utils.ocr_provider import OCRResult, embed_text_layer
from app.utils.processing_budget import ProcessingBudget
from app.utils.scan_cleanup import ScanCleanupSkipped, clean_scan
from app.views.files import _compute_processing_flow

pytestmark = pytest.mark.unit


def _paper() -> Image.Image:
    page = Image.new("L", (600, 800), 0)
    ImageDraw.Draw(page).rectangle((60, 80, 540, 720), fill=255)
    return page.rotate(3)


def _pages(path: Path, count: int, *, text: bool = False) -> None:
    writer = PdfWriter()
    for index in range(count):
        page = writer.add_blank_page(width=432, height=576)
        if text and index == 0:
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            page[NameObject("/Resources")][NameObject("/Font")] = DictionaryObject({NameObject("/F"): font})
            stream = DecodedStreamObject()
            stream.set_data(b"BT /F 12 Tf 12 60 Td (Text already here) Tj ET")
            page[NameObject("/Contents")] = stream
    writer.write(path)


def _copy_scan(cmd, **kwargs):
    shutil.copyfile(cmd[-2], cmd[-1])
    return subprocess.CompletedProcess(cmd, 0, stderr="    1 page is facing down, confidence 12.35 - will rotate")


@pytest.fixture(autouse=True)
def straight_pages(request):
    """Tests that replace OCRmyPDF have no Tesseract that could measure a tilt either."""
    if "test_real" in request.node.name:
        yield None
        return
    with patch("app.utils.scan_deskew.straighten_pages", return_value=[]) as straighten:
        yield straighten


@pytest.fixture
def working_copy(tmp_path, db_session, monkeypatch):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    monkeypatch.setattr(settings, "ocr_embed_text_layer", False)
    monkeypatch.setattr(settings, "scan_cleanup_enabled", True)
    path = tmp_path / "tmp" / "scan.pdf"
    path.parent.mkdir()
    _paper().save(path, resolution=100)
    record = FileRecord(
        filehash="synthetic", local_filename=str(path), file_size=path.stat().st_size, ai_metadata='{"title":"keep"}'
    )
    db_session.add(record)
    db_session.commit()
    with (
        patch("app.tasks.clean_scan_pages.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.clean_scan_pages.log_task_progress"),
    ):
        yield path, record


def test_crop_deskewed_scan_and_disable_recognition(tmp_path, straight_pages):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    _paper().save(source, resolution=100)
    original = source.read_bytes()
    with (
        patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
        patch("app.utils.ocr_provider.subprocess.run", side_effect=_copy_scan) as run,
        patch("app.utils.scan_cleanup.convert_from_path", return_value=[_paper()]) as render,
    ):
        result = clean_scan(str(source), str(output), language="deu+eng")
    assert result == {"pages": 1, "rotated": [0], "deskewed": True, "cropped": [0]}
    assert source.read_bytes() == original
    cmd = run.call_args.args[0]
    for option, value in {
        "--tesseract-timeout": "0",
        "--rotate-pages-threshold": "8",
        "--output-type": "pdf",
        "--optimize": "0",
        "--jobs": "1",
        "-l": "deu+eng",
    }.items():
        assert cmd[cmd.index(option) + 1] == value
    assert {"--skip-text", "--rotate-pages"} <= set(cmd)
    # OCRmyPDF replaces the page by one large picture with any of the first three.
    assert not {"--deskew", "--force-ocr", "--clean-final", "--redo-ocr", "--sidecar"}.intersection(cmd)
    straight_pages.assert_called_once()
    assert straight_pages.call_args.kwargs["scan_pages"] == [0]
    assert run.call_args.kwargs["env"]["OMP_THREAD_LIMIT"] == "1"
    assert render.call_args.kwargs["dpi"] == 100
    assert render.call_args.kwargs["grayscale"] is True
    page = PdfReader(output).pages[0]
    assert page.cropbox == page.mediabox
    # At 3 degrees, the majority-bright projection starts about four pixels
    # inside the unturned paper on each side, before adding the 2% margin.
    assert list(map(float, page.cropbox)) == pytest.approx([37.5, 48.4, 394.5, 527.5], abs=1)
    assert not page.extract_text()


@pytest.mark.parametrize("fill", [0, 255])
def test_mostly_dark_or_full_page_not_cropped(tmp_path, fill):
    path = tmp_path / "photo.pdf"
    image = Image.new("L", (600, 800), fill)
    ImageDraw.Draw(image).rectangle((150, 200, 450, 600), fill=255)
    image.save(path, resolution=100)
    with (
        patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
        patch("app.utils.ocr_provider.subprocess.run", side_effect=_copy_scan),
        patch("app.utils.scan_cleanup.convert_from_path", return_value=[image]),
    ):
        result = clean_scan(str(path), str(path), language="eng")
    assert not result["cropped"]
    assert float(PdfReader(path).pages[0].mediabox.width) == 432


def test_digital_pdf_is_byte_identical_and_mixed_only_touches_image_pages(tmp_path):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    _pages(source, 1, text=True)
    with patch("app.utils.ocr_provider.subprocess.run") as run:
        result = clean_scan(str(source), str(output), language="eng")
        run.assert_not_called()
    assert not result["deskewed"]
    assert source.read_bytes() == output.read_bytes()
    _pages(source, 2, text=True)
    with (
        patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
        patch("app.utils.ocr_provider.subprocess.run", side_effect=_copy_scan) as run,
        patch("app.utils.scan_cleanup.convert_from_path", return_value=[_paper()]) as render,
    ):
        result = clean_scan(str(source), str(output), language="eng")
    cmd = run.call_args.args[0]
    assert cmd[cmd.index("--pages") + 1] == "2"
    assert result["cropped"] == [1]
    assert render.call_args.kwargs["first_page"] == render.call_args.kwargs["last_page"] == 2
    assert PdfReader(output).pages[0].extract_text() == "Text already here"


@pytest.mark.parametrize(("pages", "seconds"), [(4, 60), (10, 150), (40, 300)])
def test_single_document_deadline_includes_rendering(tmp_path, pages, seconds):
    path = tmp_path / "scan.pdf"
    _pages(path, pages)
    before = path.read_bytes()
    with (
        patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
        patch("app.utils.ocr_provider.subprocess.run", side_effect=_copy_scan) as run,
        patch("app.utils.scan_cleanup.convert_from_path", side_effect=TimeoutError) as render,
        pytest.raises(ScanCleanupSkipped, match="budget_exhausted"),
    ):
        clean_scan(str(path), str(path), language="eng")
    assert run.call_args.kwargs["timeout"] == seconds
    assert 0 < render.call_args.kwargs["timeout"] <= seconds
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("failure", "reason"),
    [(FileNotFoundError(), "unavailable"), (subprocess.TimeoutExpired("ocrmypdf", 60), "budget_exhausted")],
)
def test_skip_on_worker_error_and_continue_ocr_once(working_copy, failure, reason):
    path, record = working_copy
    before = path.read_bytes()
    with (
        patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
        patch("app.utils.ocr_provider.subprocess.run", side_effect=failure) as run,
        patch("app.tasks.clean_scan_pages.process_with_ocr.delay") as queue,
        patch("app.tasks.clean_scan_pages.log_task_progress") as log,
    ):
        result = clean_scan_pages.run(path.name, record.id, language="deu")
        duplicate = clean_scan_pages.run(path.name, record.id)
    assert result["status"] == "skipped" and result["reason"] == reason
    assert duplicate["reason"] == "stale_or_duplicate"
    assert path.read_bytes() == before
    assert log.call_args.args[1:3] == ("clean_scan", "skipped")
    assert json.loads(log.call_args.kwargs["detail"])["seconds"] >= 0
    queue.assert_called_once()
    assert queue.call_args.args[:2] == (path.name, record.id)
    assert queue.call_args.kwargs["language"] == "deu"
    run.assert_called_once()
    metadata = json.loads(record.ai_metadata)
    assert metadata["title"] == "keep"
    budget = ProcessingBudget.from_metadata(1, metadata)
    assert budget.remaining() == 0 if reason == "budget_exhausted" else budget.remaining() < 60


@pytest.mark.parametrize("pages", [41, 61])
def test_limits_route_and_optional_status(working_copy, pages):
    path, record = working_copy
    assert settings.scan_cleanup_max_pages == 40
    _pages(path, pages)
    with (
        patch("app.utils.ocr_provider.subprocess.run") as run,
        patch("app.tasks.clean_scan_pages.process_with_ocr.delay") as queue,
    ):
        result = clean_scan_pages.run(path.name, record.id)
        assert result["reason"] == "page_limit"
        queue.assert_called_once()
        with path.open("ab") as stream:
            stream.truncate(100 * 1024 * 1024 + 1)
        with pytest.raises(ScanCleanupSkipped, match="size_limit"):
            clean_scan(str(path), str(path), language="eng")
        run.assert_not_called()
    assert clean_scan_pages.max_retries == 0
    assert (clean_scan_pages.soft_time_limit, clean_scan_pages.time_limit) == (330, 360)
    assert celery.conf.task_routes[clean_scan_pages.name]["queue"] == celery.conf.task_default_queue
    assert "clean_scan" not in PROCESSING_STATUS_STEPS
    log = SimpleNamespace(
        step_name="clean_scan", task_id="a", status="skipped", timestamp=1, message="", detail=json.dumps(result)
    )
    flow = _compute_processing_flow([log], locale="de")
    step = next(s for s in flow if s["key"] == "clean_scan")
    assert step["status"] == "skipped" and "zu viele Seiten" in step["message"]


def test_only_current_copy_can_be_cleaned(working_copy):
    path, record = working_copy
    with (
        patch("app.tasks.clean_scan_pages.clean_scan") as clean,
        patch("app.tasks.clean_scan_pages.process_with_ocr.delay") as queue,
    ):
        assert clean_scan_pages.run("../original/scan.pdf", record.id)["reason"] == "invalid_copy"
        assert clean_scan_pages.run(path.name, record.id, owner_id="other")["reason"] == "stale_or_duplicate"
        with patch("app.tasks.clean_scan_pages.has_file_role", return_value=False):
            assert clean_scan_pages.run(path.name, record.id)["status"] == "skipped"
        clean.assert_not_called()
        queue.assert_not_called()


def test_intake_and_reprocessing_use_new_copy_and_respect_opt_out(tmp_path, db_session, monkeypatch):
    source = tmp_path / "in.pdf"
    _paper().save(source, resolution=100)
    received = source.read_bytes()
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "scan_cleanup_enabled", True)
    with (
        patch("app.tasks.process_document.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.clean_scan_pages.delay") as clean,
        patch("app.tasks.process_document.process_with_ocr.delay") as ocr,
    ):
        result = process_document.run(str(source), force_cloud_ocr=True)
        record = db_session.get(FileRecord, result["file_id"])
        original = Path(record.original_file_path)
        first = Path(record.local_filename)
        first.write_bytes(b"changed")
        process_document.run(str(original), file_id=record.id, force_cloud_ocr=True)
        assert clean.call_count == 2
        assert Path(record.local_filename) != first
        assert Path(record.local_filename).read_bytes() == original.read_bytes() == received
        ocr.assert_not_called()
        monkeypatch.setattr(settings, "scan_cleanup_enabled", False)
        process_document.run(str(original), file_id=record.id, force_cloud_ocr=True)
        assert clean.call_count == 2
        ocr.assert_called_once()


@pytest.mark.parametrize("crop_fails", [False, True])
def test_combined_embedding_leaves_text_in_the_pdf(working_copy, monkeypatch, crop_fails):
    path, record = working_copy
    before = path.read_bytes()
    monkeypatch.setattr(settings, "ocr_embed_text_layer", True)
    monkeypatch.setattr(settings, "ocr_providers", "tesseract")
    provider = Mock()
    provider.name = "tesseract"

    def recognize(cmd, **kwargs):
        _pages(Path(cmd[-1]), 1, text=True)
        return subprocess.CompletedProcess(cmd, 0, stderr="1 page is facing down, confidence 12.35 - will rotate")

    with (
        patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
        patch("app.utils.ocr_provider.subprocess.run", side_effect=recognize) as run,
        patch(
            "app.utils.scan_cleanup.convert_from_path",
            return_value=[_paper()],
            side_effect=TimeoutError if crop_fails else None,
        ),
        patch("app.tasks.clean_scan_pages.process_with_ocr.delay") as queue,
        patch("app.tasks.clean_scan_pages.log_task_progress") as log,
        patch("app.tasks.process_with_ocr.get_ocr_providers", return_value=[provider]),
        patch("app.tasks.process_with_ocr.log_task_progress"),
        patch("app.tasks.process_with_ocr.check_text_quality"),
        patch("app.tasks.process_with_ocr.SessionLocal", return_value=nullcontext(Mock())),
        patch("app.tasks.process_with_ocr.rotate_pdf_pages.delay") as rotate,
    ):
        outcome = clean_scan_pages.run(path.name, record.id)
        process_with_ocr.run(*queue.call_args.args, **queue.call_args.kwargs)
    # A second pass adds the layer only when the cleaned copy had to be dropped.
    assert run.call_count == (2 if crop_fails else 1)
    assert "Text already here" in PdfReader(path).pages[0].extract_text()
    cmd = run.call_args_list[0].args[0]
    assert "--tesseract-timeout" not in cmd and "--deskew" not in cmd and "--rotate-pages" in cmd
    provider.process.assert_not_called()
    assert "Text already here" not in str(outcome) + str(log.call_args_list)
    if crop_fails:
        assert outcome["reason"] == "budget_exhausted"
        assert path.read_bytes() != before
        rotate.assert_called_once_with(path.name, "Text already here", {}, record.id)
    else:
        assert outcome["status"] == "success"
        rotate.assert_called_once_with(path.name, "Text already here", {}, record.id, handled_pages=[0])


def test_long_scan_still_gets_a_text_layer(working_copy, monkeypatch):
    """Clean-up skips long documents, but their PDF must not lose the text layer."""
    path, record = working_copy
    _pages(path, 3)
    monkeypatch.setattr(settings, "ocr_embed_text_layer", True)
    monkeypatch.setattr(settings, "ocr_providers", "tesseract")
    monkeypatch.setattr(settings, "scan_cleanup_max_pages", 2)
    provider = Mock()
    provider.name = "tesseract"
    provider.process.return_value = OCRResult(provider="tesseract", text="Recognized")

    def recognize(cmd, **kwargs):
        _pages(Path(cmd[-1]), 3, text=True)
        return subprocess.CompletedProcess(cmd, 0, stderr="")

    with (
        patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
        patch("app.utils.ocr_language_manager.ensure_tesseract_languages", return_value=[]),
        patch("app.utils.ocr_provider.subprocess.run", side_effect=recognize) as run,
        patch("app.tasks.clean_scan_pages.process_with_ocr.delay") as queue,
        patch("app.tasks.process_with_ocr.get_ocr_providers", return_value=[provider]),
        patch("app.tasks.process_with_ocr.log_task_progress"),
        patch("app.tasks.process_with_ocr.check_text_quality"),
        patch("app.tasks.process_with_ocr.SessionLocal", return_value=nullcontext(Mock())),
        patch("app.tasks.process_with_ocr.rotate_pdf_pages.delay") as rotate,
    ):
        assert clean_scan_pages.run(path.name, record.id)["reason"] == "page_limit"
        process_with_ocr.run(*queue.call_args.args, **queue.call_args.kwargs)
    run.assert_called_once()
    assert run.call_args.kwargs["timeout"] == 600
    assert "Text already here" in PdfReader(path).pages[0].extract_text()
    rotate.assert_called_once_with(path.name, "Recognized", {}, record.id)


def test_photo_fallback_keeps_the_normal_ocr_step(working_copy, monkeypatch):
    """The photo engine runs in the OCR step, so clean-up must not recognize the text itself."""
    path, record = working_copy
    monkeypatch.setattr(settings, "ocr_embed_text_layer", True)
    monkeypatch.setattr(settings, "ocr_photo_fallback", True)
    monkeypatch.setattr(settings, "ocr_providers", "tesseract")
    cleaned = {"pages": 1, "rotated": [], "deskewed": True, "cropped": []}
    with (
        patch("app.tasks.clean_scan_pages.clean_scan", return_value=cleaned) as clean,
        patch("app.tasks.clean_scan_pages.process_with_ocr.delay") as queue,
    ):
        clean_scan_pages.run(path.name, record.id)
    assert clean.call_args.kwargs["embedded_pages"] is None
    assert queue.call_args.kwargs["scan_embedding"] is None
    assert queue.call_args.kwargs["scan_text"] is None


def test_text_layer_is_on_by_default():
    """Searchable PDFs are a core task; #1185 once switched them off unnoticed."""
    assert type(settings).model_fields["ocr_embed_text_layer"].default is True


@pytest.mark.skipif(not shutil.which("ocrmypdf") or not shutil.which("tesseract"), reason="needs OCRmyPDF")
def test_real_scan_is_searchable_afterwards(tmp_path):
    """Run the real tools: every page of the cleaned scan and of the plain pass carries its text."""
    font = ImageFont.load_default(size=60)
    sheets = []
    for number in ("one", "two"):
        sheet = Image.new("L", (1240, 1754), 255)
        ImageDraw.Draw(sheet).text((120, 300), f"Rental contract page {number}", font=font, fill=0)
        sheets.append(sheet)
    source, cleaned, plain = (tmp_path / name for name in ("in.pdf", "cleaned.pdf", "plain.pdf"))
    sheets[0].save(source, resolution=150, save_all=True, append_images=sheets[1:])
    texts: list[str] = []
    clean_scan(str(source), str(cleaned), language="eng", embedded_pages=texts)
    assert embed_text_layer(str(source), str(plain), language="eng")
    for result in (cleaned, plain):
        found = [page.extract_text() for page in PdfReader(result).pages]
        assert ["Rental contract" in text for text in found] == [True, True]
    assert len(texts) == 2


def test_azure_does_not_turn_same_page_twice(working_copy):
    path, record = working_copy
    _pages(path, 2)
    with (
        patch("app.tasks.rotate_pdf_pages.log_task_progress"),
        patch("app.tasks.rotate_pdf_pages.extract_metadata_with_gpt.delay") as extract,
    ):
        result = rotate_pdf_pages.run(path.name, "text", {"0": 90, "1": 90}, record.id, handled_pages=[0])
    assert result["applied_rotations"] == {"1": 270}
    assert [page.rotation for page in PdfReader(path).pages] == [0, 270]
    extract.assert_called_once()


def test_shared_budget_round_trip():
    metadata = {}
    budget = ProcessingBudget(9)
    budget.spend(32)
    budget.save(metadata)
    restored = ProcessingBudget.from_metadata(9, metadata)
    assert restored.remaining() == 103
    restored.spend(120)
    assert restored.remaining() == 0
    with pytest.raises(ValueError):
        restored.spend(-1)


@pytest.mark.skipif(shutil.which("ocrmypdf") is None, reason="OCRmyPDF is not installed")
def test_real_ocrmypdf_turns_upside_down_page_without_writing_text(tmp_path):
    source, output = tmp_path / "upside-down.pdf", tmp_path / "upright.pdf"
    image = Image.new("L", (1200, 1600), 0)
    draw = ImageDraw.Draw(image)
    draw.rectangle((70, 90, 1130, 1510), fill=255)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 30)
    except OSError:
        font = ImageFont.load_default(size=30)
    for i in range(25):
        draw.text(
            (120, 132 + 48 * i), f"{i}. The invoice is due today, please pay the amount of $750.", font=font, fill=0
        )
    image.rotate(183).save(source, resolution=150)
    if any(shutil.which(tool) is None for tool in ("tesseract", "pdfinfo", "pdftoppm")):
        # A Python-only installation includes the real OCRmyPDF executable,
        # but may lack its native dependencies. Verify safe fallback there.
        original = source.read_bytes()
        with pytest.raises(ScanCleanupSkipped, match="unavailable"):
            clean_scan(str(source), str(output), language="eng")
        assert source.read_bytes() == original and not output.exists()
        return
    result = clean_scan(str(source), str(output), language="eng")
    assert result["rotated"] == result["cropped"] == [0]
    assert not PdfReader(output).pages[0].extract_text()
    with convert_from_path(str(output), dpi=100, grayscale=True, use_cropbox=True)[0] as upright:
        # Text starts near the top and the bottom margin is intentionally empty.
        w, h = upright.size
        top = ImageStat.Stat(upright.crop((0.1 * w, 0.08 * h, 0.9 * w, 0.14 * h)))
        bottom = ImageStat.Stat(upright.crop((0.1 * w, 0.86 * h, 0.9 * w, 0.92 * h)))
        assert top.mean[0] + 10 < bottom.mean[0]
