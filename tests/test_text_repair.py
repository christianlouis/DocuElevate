"""Synthetic, offline verification of text repair before metadata extraction."""

import json
import os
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
from app.models import FileRecord, PrivacyRuleModel, SharedLink, TribeMembership
from app.tasks.batch_tasks import _reprocess_source_path
from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.tasks.process_document import process_document
from app.utils.ai_consent import ai_owner_scope
from app.utils.text_repair import completed_repair_source, repair_text, retain_repair_history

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


def test_kept_text_has_no_nul_character(document, db_session: Session) -> None:
    """PostgreSQL cannot read metadata with a NUL character, and the search then failed for every letter."""
    path, record = document
    with patch(RUN, side_effect=recognize):
        repair_text(path.name, "\x00" + BAD, 1, "job")
    db_session.refresh(record)
    assert json.loads(record.ai_metadata)["text_before_repair"] == BAD


def test_provider_retry_reuses_repaired_pdf_and_text(document, db_session: Session) -> None:
    """Celery can retry with the old arguments after a transient provider failure."""
    path, record = document
    provider = Mock()
    provider.chat_completion.side_effect = [TimeoutError(), '{"title":"Test","confidence_score":70}']
    module = "app.tasks.extract_metadata_with_gpt."
    with (
        patch(RUN, side_effect=recognize) as run,
        patch("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch(module + "get_ai_provider", return_value=provider),
        patch(module + "ai_enabled_for_file", return_value=True),
        patch(module + "is_ai_provider_configured", return_value=True),
        patch(module + "log_task_progress"),
        patch(module + "embed_metadata_into_pdf") as embed,
        ai_owner_scope("alice"),
    ):
        extract_metadata_with_gpt.request.id = "job"
        with pytest.raises(TimeoutError):
            extract_metadata_with_gpt.__wrapped__(path.name, BAD, 1)
        embed.delay.assert_not_called()
        result = extract_metadata_with_gpt.__wrapped__(path.name, BAD, 1)
        run.assert_called_once()
        embed.delay.assert_called_once()
        repaired, text, metadata, file_id = embed.delay.call_args.args
        assert file_id == record.id and Path(repaired) != path and Path(repaired).is_file()
        assert text == GOOD.strip()
        assert result["s3_file"] == path.name and "text_repair" not in metadata and "text_before_repair" not in metadata
        for call in provider.chat_completion.call_args_list:
            assert call.kwargs["model"] == (settings.ai_model or settings.openai_model)
            assert GOOD.strip() in str(call.kwargs["messages"])


def test_retry_requires_owner_and_current_copies(
    document, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry cannot read a different owner's repaired text or reuse changed working files."""
    path, record = document
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    record.tenant_id, record.tribe_id = "test", "team"
    for user in ("alice", "bob"):
        db_session.add(TribeMembership(tenant_id="test", tribe_id="team", user_id=user))
    db_session.commit()
    with patch(RUN, side_effect=recognize) as run, ai_owner_scope("alice"):
        output, text = repair_text(path.name, BAD, 1, "job")
        assert text == GOOD.strip()
        with ai_owner_scope("bob"):
            assert repair_text(path.name, BAD, 1, "job") == (path.name, BAD)
        assert repair_text(path.name, BAD, 1, "job") == (output, text)
        Path(output).write_bytes(b"changed")
        assert repair_text(path.name, BAD, 1, "job") == (path.name, BAD)
        run.assert_called_once()


def test_retry_rejects_replaced_source(document) -> None:
    path, _ = document
    with patch(RUN, side_effect=recognize) as run:
        assert repair_text(path.name, BAD, 1, "job")[1] == GOOD.strip()
        path.write_bytes(path.read_bytes() + b"\n% new version")
        assert repair_text(path.name, BAD, 1, "job") == (path.name, BAD)
        run.assert_called_once()


def test_reprocessing_after_embedding_keeps_repaired_layer(
    document, db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a finished, unchanged repair can supply a subsequent full processing run."""
    from fpdf import FPDF

    def searchable(command, **kwargs):
        response = recognize(command, **kwargs)
        writer = FPDF()
        writer.add_page()
        writer.set_font("Helvetica", size=12)
        writer.multi_cell(0, 7, GOOD)
        writer.output(command[-1])
        return response

    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "enable_text_quality_check", False)
    path, record = document
    original = tmp_path / "original" / "scan.pdf"
    original.parent.mkdir()
    before = path.read_bytes()
    original.write_bytes(before)
    previous = tmp_path / "processed" / "previous.pdf"
    previous.parent.mkdir()
    previous.write_bytes(before)
    record.original_file_path = str(original)
    record.processed_file_path = str(previous)
    record.tenant_id, record.tribe_id = "test", "group"
    for user in ("alice", "bob"):
        db_session.add(TribeMembership(tenant_id="test", tribe_id="group", user_id=user))
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    with (
        ai_owner_scope("alice"),
        patch(RUN, side_effect=searchable) as run,
        patch("app.tasks.embed_metadata_into_pdf.SessionLocal", factory),
        patch("app.tasks.embed_metadata_into_pdf.log_task_progress"),
        patch("app.tasks.embed_metadata_into_pdf._dispatch_metadata_updated_webhook"),
        patch("app.utils.meilisearch_client.index_document"),
        patch("app.tasks.embed_metadata_into_pdf.finalize_document_storage.delay"),
        patch("app.tasks.process_document.SessionLocal", factory),
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.extract_metadata_with_gpt.delay") as extract,
    ):
        output, text = repair_text(path.name, BAD, record.id, "job")
        db_session.refresh(record)
        assert completed_repair_source(record, db_session) is None
        embed_metadata_into_pdf.__wrapped__(output, text, {}, record.id, fallback_name=path.name)
        db_session.refresh(record)
        assert not path.exists() and not Path(output).exists()
        processed = Path(record.processed_file_path)
        assert completed_repair_source(record, db_session) == str(processed)
        with ai_owner_scope("bob"):
            assert completed_repair_source(record, db_session) is None
        assert _reprocess_source_path(record) == str(original)
        process_document.run(str(original), file_id=record.id)
        extract.assert_called_once()
        filename, recovered, _ = extract.call_args.args
        assert "Die Rechnung" in recovered and (tmp_path / "tmp" / filename).read_bytes() == processed.read_bytes()
        embed_metadata_into_pdf.__wrapped__(filename, recovered, {"title": "Checked"}, record.id)
        db_session.refresh(record)
        assert completed_repair_source(record, db_session) == record.processed_file_path != str(processed)
        assert processed.is_file() and previous.is_file() and original.read_bytes() == before
        run.assert_called_once()
        original.write_bytes(before + b"\n% new document version")
        assert completed_repair_source(record, db_session) is None


@pytest.mark.parametrize("manual", [None, False])
def test_backlog_checks_newly_readable_content_before_commit(
    document, db_session: Session, tmp_path: Path, manual: bool | None
) -> None:
    """Repair can reveal a keyword even when no metadata extraction will follow."""
    from app.tasks.repair_text import repair_backlog_document

    source, record = document
    original = tmp_path / "original" / "scan.pdf"
    processed = tmp_path / "processed" / "copy.pdf"
    for path in (original, processed):
        path.parent.mkdir()
        path.write_bytes(source.read_bytes())
    record.original_file_path, record.processed_file_path = str(original), str(processed)
    record.ocr_text, record.privacy_manual_override = BAD, manual
    link = SharedLink(token="sample", file_id=record.id, owner_id="alice", is_active=True)
    rule = PrivacyRuleModel(owner_id="alice", name="Bills", rule_type="content_keyword", pattern="Rechnung")
    db_session.add_all([link, rule])
    db_session.commit()
    with (
        ai_owner_scope("alice"),
        patch("app.tasks.repair_text.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.utils.text_repair.queue_privacy_reconciliation") as reconcile,
        patch(RUN, side_effect=recognize),
    ):
        assert repair_backlog_document.run(record.id, "alice") == "replaced"
        db_session.refresh(record)
        db_session.refresh(link)
        assert record.is_private is (manual is None)
        assert link.is_active is (manual is not None)
        if manual is None:
            reconcile.assert_called_once_with([record.id])
        else:
            reconcile.assert_not_called()
        assert completed_repair_source(record, db_session) == str(processed)
        # A symlink to the very same inode outside processed/ is not an owned input.
        outside = processed.rename(tmp_path / processed.name)
        processed.symlink_to(outside)
        assert completed_repair_source(record, db_session) is None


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
    with patch(RUN) as run, patch("app.utils.text_repair.shutil.copyfile") as copy:
        assert repair_text(path.name, BAD, 1, "task") == (path.name, BAD)
        run.assert_not_called()
        copy.assert_not_called()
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


def test_repair_rejects_another_files_source(document, tmp_path: Path) -> None:
    other = tmp_path / "tmp" / "another.pdf"
    pdf(other)
    with patch(RUN) as run:
        assert repair_text(other.name, BAD, 1, "task") == (other.name, BAD)
        run.assert_not_called()


def test_repair_save_error_keeps_input(document) -> None:
    name = document[0].name
    with patch(RUN, side_effect=recognize), patch("app.utils.text_repair._finish", side_effect=RuntimeError):
        assert repair_text(name, BAD, 1, "task") == (name, BAD)


def test_cli_owner_scope_pause_and_dry_run(document, db_session: Session) -> None:
    from click.testing import CliRunner

    from app.cli import cli

    path, record = document
    record.ocr_text = BAD
    record.processed_file_path = str(path)
    db_session.commit()
    args = ["--token", "synthetic", "repair-text", "--owner", "alice", "--limit", "1"]
    runner = CliRunner()
    with (
        patch("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.utils.user_scope.get_current_owner_id", return_value="alice"),
        patch("app.tasks.repair_text.repair_backlog_document.apply_async") as queue,
        patch("app.api.queue.read_queue_depths") as depth,
        patch("time.sleep") as sleep,
    ):
        result = runner.invoke(cli, args + ["--dry-run"])
        assert result.exit_code == 0 and result.output.strip() == "1"
        assert BAD not in result.output
        forbidden = runner.invoke(cli, args[:-3] + ["other"])
        assert forbidden.exit_code != 0 and "must belong" in forbidden.output
        queue.assert_not_called()
        depth.assert_not_called()
        depth.side_effect = [
            {"queues": {"document_processor": None}},
            {"queues": {"document_processor": 20, "document_processor\x06\x169": 1}},
            {"queues": {"document_processor": 20}},
        ]
        queue.return_value.get.return_value = "replaced"
        result = runner.invoke(cli, args)
        assert result.exit_code == 0 and "replaced" in result.output
        assert sleep.call_count == 2
        queue.assert_called_once_with(args=(1, "alice"), priority=9)
        queue.return_value.get.assert_called_once_with(timeout=420)


def test_backlog_updates_only_the_owned_processed_copy(document, db_session: Session, tmp_path: Path) -> None:
    from app.tasks.repair_text import repair_backlog_document

    original, record = document
    path = tmp_path / "processed" / "example.pdf"
    path.parent.mkdir()
    path.write_bytes(original.read_bytes() + b"\n% previous processed copy")
    record.original_file_path = str(original)
    record.processed_file_path = str(path)
    record.ocr_text = BAD
    db_session.commit()
    before = original.read_bytes()
    with (
        patch("app.tasks.repair_text.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch(RUN, side_effect=recognize) as run,
    ):
        assert repair_backlog_document.run(1, "bob") == "skipped"
        run.assert_not_called()
        assert repair_backlog_document.run(1, "alice") == "replaced"
        assert repair_backlog_document.run(1, "alice") == "unchanged"
        run.assert_called_once()
    db_session.refresh(record)
    assert record.ocr_text == GOOD.strip()
    assert original.read_bytes() == before and path.is_file()
    assert b"previous processed copy" not in path.read_bytes()
    assert not list(path.parent.glob("*.previous"))
    assert "working_copy" not in json.loads(record.ai_metadata)["text_repair"]


@pytest.mark.parametrize("failure", ["swap", "commit", "commit_no_links"])
def test_backlog_rolls_back_processed_pdf_and_text(document, db_session: Session, tmp_path: Path, failure: str) -> None:
    """A failed file swap or subsequent DB commit leaves the old processed copy and text together."""
    from app.tasks.repair_text import repair_backlog_document

    original, record = document
    before = original.read_bytes()
    processed = tmp_path / "processed" / "existing.pdf"
    processed.parent.mkdir()
    previous = before + b"\n% previous processed copy"
    processed.write_bytes(previous)
    record.original_file_path = str(original)
    record.processed_file_path = str(processed)
    record.ocr_text = BAD
    db_session.commit()
    replace = os.replace
    commit = Session.commit
    attempted = Mock()

    def fail_swap(source: Path, destination: Path) -> None:
        if failure == "swap" and destination == processed:
            attempted()
            raise OSError("simulated publication failure")
        replace(source, destination)

    def fail_commit(db: Session) -> None:
        if failure.startswith("commit") and processed.read_bytes() != previous:
            attempted()
            raise RuntimeError("simulated database failure")
        commit(db)

    with (
        patch("app.tasks.repair_text.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch(RUN, side_effect=recognize),
        patch("app.utils.text_repair.os.replace", side_effect=fail_swap),
        patch("app.utils.text_repair.os.link", side_effect=OSError() if failure == "commit_no_links" else os.link),
        patch.object(Session, "commit", fail_commit),
    ):
        assert repair_backlog_document.run(1, "alice") == "unchanged"
    attempted.assert_called_once()
    db_session.refresh(record)
    assert record.ocr_text == BAD and record.processed_file_path == str(processed)
    assert json.loads(record.ai_metadata)["text_repair"]["result"] == "failed"
    assert original.read_bytes() == before and processed.read_bytes() == previous
    assert not list(processed.parent.glob("*.previous"))
    assert not list(original.parent.glob("repair-*.pdf"))


def test_sidecar_excludes_repair_backup(tmp_path: Path) -> None:
    from app.tasks.embed_metadata_into_pdf import persist_metadata

    metadata = {"text_before_repair": BAD, "text_repair": {"ran": True}, "title": "Example"}
    saved = persist_metadata(metadata, str(tmp_path / "example.pdf"))
    assert json.loads(Path(saved).read_text()) == {"title": "Example"}


def test_pdf_inspection_shares_deadline(document, db_session: Session) -> None:
    path, record = document
    record.ai_metadata = '{"processing_budget":{"pages":1,"spent_seconds":12}}'
    db_session.commit()
    with patch("app.utils.text_repair.PdfReader", side_effect=TimeoutError), patch(RUN) as run:
        assert repair_text(path.name, BAD, 1, "task") == (path.name, BAD)
        run.assert_not_called()
    db_session.refresh(record)
    state = json.loads(record.ai_metadata)
    assert state["processing_budget"]["spent_seconds"] == 60
    assert state["text_repair"]["result"] == "skipped"
    assert state["text_repair"]["reason"] == "budget_exhausted"


def test_repair_appears_only_when_logged_and_is_never_required() -> None:
    from types import SimpleNamespace

    from app.views.files import _compute_processing_flow

    assert not any(step["key"] == "repair_text" for step in _compute_processing_flow([]))
    log = SimpleNamespace(
        step_name="repair_text",
        status="skipped",
        message="budget_exhausted",
        timestamp=None,
        task_id="job",
        detail=None,
    )
    steps = _compute_processing_flow([log], locale="de")
    repair = next(step for step in steps if step["key"] == "repair_text")
    assert repair["label"] == "Unlesbaren Text reparieren"
    assert "zu wenig Zeit" in repair["message"]
    assert repair["status"] == "skipped" and not repair["can_retry"]
