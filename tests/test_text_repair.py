"""Synthetic, offline verification of text repair before metadata extraction."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter
from sqlalchemy.orm import Session, sessionmaker

from app.api.review_queue import enqueue_low_confidence_review
from app.config import settings
from app.models import FileRecord
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.utils.text_repair import repair_text, retain_repair_history

GOOD = "Die Rechnung und der Betrag sind auf Seite eins. Bitte geben Sie die Nummer an. " * 5
BAD = "xxyyzqqklm " * 40
RUN = "app.utils.pdf_repair.subprocess.run"


def pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=250, height=350)
    writer.write(path)


@pytest.fixture
def document(tmp_path: Path, db_session: Session, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "text_repair_enabled", True)
    work = tmp_path / "tmp"
    work.mkdir()
    source = work / "sample.pdf"
    pdf(source)
    record = FileRecord(
        id=1,
        owner_id="alice",
        filehash="sample",
        file_size=source.stat().st_size,
        local_filename=str(source),
        ai_metadata='{"ai_level":1}',
    )
    db_session.add(record)
    db_session.commit()
    with (
        patch("app.utils.text_repair.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.utils.text_repair.log_task_progress"),
    ):
        yield source, record


def recognize(command, **kwargs):
    assert kwargs["env"]["OMP_THREAD_LIMIT"] == "1"
    assert 0 < kwargs["timeout"] <= 60
    assert all(flag in command for flag in ["--force-ocr", "--rotate-pages", "--deskew", "--jobs"])
    assert command[command.index("--jobs") + 1] == "1"
    Path(command[command.index("--sidecar") + 1]).write_text(GOOD)
    pdf(Path(command[-1]))
    return subprocess.CompletedProcess(command, 0)


def test_replace_once(document, db_session: Session) -> None:
    path, record = document
    original = path.read_bytes()
    with patch(RUN, side_effect=recognize) as run:
        repaired, text = repair_text(path.name, BAD, 1, "job")
        assert text == GOOD.strip() and Path(repaired).is_file()
        assert path.read_bytes() == original and str(path) != repaired
        repair_text(path.name, BAD, 1, "job")
        run.assert_called_once()
    db_session.refresh(record)
    stored = json.loads(record.ai_metadata)
    assert record.ocr_text == text and stored["ai_level"] == 1
    assert stored["text_before_repair"] == BAD and stored["text_repair"]["result"] == "replaced"
    assert retain_repair_history(record, {})["text_repair"] == stored["text_repair"]


def test_good_and_worse(document, db_session: Session) -> None:
    path, record = document
    with patch(RUN) as run:
        assert repair_text(path.name, GOOD, 1, "job") == (path.name, GOOD)
        run.assert_not_called()
    with patch("app.utils.text_repair._recognize", return_value=BAD):
        assert repair_text(path.name, BAD, 1, "job") == (path.name, BAD)
    db_session.refresh(record)
    assert json.loads(record.ai_metadata)["text_repair"]["result"] == "kept_old"


def test_fallback(document) -> None:
    def fallback(cmd, **kwargs):
        assert kwargs["env"]["OMP_THREAD_LIMIT"] == "1"
        if cmd[0] == "ocrmypdf":
            return subprocess.CompletedProcess(cmd, 1)
        if cmd[-1] == "0":
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Rotate: 90")
        assert cmd[-4:] == ["--psm", "3", "txt", "pdf"]
        Path(cmd[2] + ".txt").write_text(GOOD)
        pdf(Path(cmd[2] + ".pdf"))
        return subprocess.CompletedProcess(cmd, 0)

    with (
        patch(RUN, side_effect=fallback) as run,
        patch("app.utils.text_repair.convert_from_path", return_value=[Image.new("L", (20, 30))]),
    ):
        assert repair_text(document[0].name, BAD, 1, "job")[1] == GOOD.strip()
        assert run.call_count == 3


def test_timeout_continues_to_same_model(document, db_session: Session) -> None:
    path, record = document
    provider = Mock()
    provider.chat_completion.return_value = '{"title":"Test","confidence_score":5}'
    module = "app.tasks.extract_metadata_with_gpt."
    with (
        patch(RUN, side_effect=subprocess.TimeoutExpired("ocrmypdf", 60)),
        patch(module + "get_ai_provider", return_value=provider),
        patch(module + "ai_enabled_for_file", return_value=True),
        patch(module + "is_ai_provider_configured", return_value=True),
        patch(module + "log_task_progress"),
        patch(module + "embed_metadata_into_pdf") as embed,
    ):
        extract_metadata_with_gpt.request.id = "job"
        extract_metadata_with_gpt.__wrapped__(path.name, BAD, 1)
        assert provider.chat_completion.call_args.kwargs["model"] == (settings.ai_model or settings.openai_model)
        assert embed.delay.call_args.args[1] == BAD
    db_session.refresh(record)
    assert json.loads(record.ai_metadata)["text_repair"]["result"] == "skipped"


@pytest.mark.parametrize("confidence,sender,recipient", [(10, "Company", "Person"), (90, "Unknown", "Unknown")])
def test_unreadable_review(document, db_session: Session, confidence: int, sender: str, recipient: str) -> None:
    metadata = {
        "text_repair": {"ran": True, "result": "replaced"},
        "confidence_score": confidence,
        "absender": sender,
        "empfaenger": recipient,
    }
    item = enqueue_low_confidence_review(db_session, document[1], metadata, 0)
    assert item.reason == "text_unreadable"


def test_shared_deadline(document, db_session: Session) -> None:
    path, record = document
    record.ai_metadata = '{"processing_budget":{"pages":1,"spent_seconds":32}}'
    db_session.commit()
    with patch(RUN) as run:
        assert repair_text(path.name, BAD, 1, "task") == (path.name, BAD)
        run.assert_not_called()
    db_session.refresh(record)
    assert json.loads(record.ai_metadata)["text_repair"]["reason"] == "budget_exhausted"


@pytest.mark.skipif(shutil.which("ocrmypdf") is None, reason="requires OCRmyPDF")
def test_real_ocr(document) -> None:
    if any(shutil.which(name) is None for name in ("tesseract", "gs", "pdftoppm")):
        pytest.skip("requires native OCR tools")
    path, _ = document
    image = Image.new("RGB", (1850, 2100), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("DejaVuSans.ttf", 38)
    for i in range(16):
        draw.text((100, 100 + i * 100), "Invoice from the company. Date 2026-02-01. Page one.", fill="black", font=font)
    image.rotate(180).save(path, resolution=200)
    output, text = repair_text(path.name, BAD, 1, "task")
    assert output != path.name and "Invoice" in text
