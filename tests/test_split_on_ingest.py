"""Tests for splitting a new stack scan on ingest (#1355 part 3)."""

import json
import logging
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw, ImageFilter
from pypdf import PdfReader
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import DocumentFact, DocumentSplitProposal, FileProcessingStep, FileRecord, SeparatorSheet, Tribe
from app.utils.document_recipients import delivery_recipients
from app.utils.separator_codes import render_sheet
from app.utils.tribe_scope import ensure_personal_scope, ensure_tribe_membership


def _make_pdf(path, pages: list[str]) -> None:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_font("Helvetica", size=10)
    for text in pages:
        pdf.add_page()
        pdf.multi_cell(0, 5, text)
    pdf.output(str(path))


def _proposed(parts: list[tuple[int, int]]) -> dict:
    return {
        "status": "proposed",
        "page_count": parts[-1][1] + 1,
        "part_count": len(parts),
        "confidence": 0.9,
        "parts": json.dumps({"parts": [{"start_page": a, "end_page": b} for a, b in parts]}),
        "detail": "ai",
    }


@pytest.fixture
def scan(db_session, tmp_path):
    path = tmp_path / "stack.pdf"
    _make_pdf(path, ["Brief A Seite 1", "Brief A Seite 2", "Brief B", "Brief C Seite 1", "Brief C Seite 2"])
    record = FileRecord(
        filehash="stack-hash",
        original_filename="stack.pdf",
        local_filename=str(path),
        original_file_path=str(path),
        file_size=path.stat().st_size,
        mime_type="application/pdf",
        owner_id="owner-1",
    )
    db_session.add(record)
    db_session.commit()
    db_session.refresh(record)
    db_session.add(FileProcessingStep(file_id=record.id, step_name="extract_metadata_with_gpt", status="pending"))
    db_session.commit()
    return record


@pytest.fixture
def task_env(db_session, tmp_path):
    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    with (
        patch("app.tasks.split_on_ingest.SessionLocal", factory),
        patch("app.tasks.split_on_ingest.log_task_progress"),
        patch("app.tasks.split_on_ingest.settings") as mock_settings,
        patch("app.tasks.process_document.process_document.delay") as delay,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_settings.split_on_ingest_min_confidence = 0.8
        mock_settings.split_on_ingest_ai_votes = 2
        yield delay


def _run(file_id: int) -> dict:
    from app.tasks.split_on_ingest import split_incoming_document

    return split_incoming_document.run(file_id, owner_id="owner-1", source_integration_id=None)


@pytest.mark.unit
def test_write_parts_writes_one_pdf_per_range(tmp_path):
    from app.tasks.split_on_ingest import write_parts

    src = tmp_path / "in.pdf"
    _make_pdf(src, ["a", "b", "c", "d"])
    written = write_parts(str(src), [(0, 1), (2, 2), (3, 3)], str(tmp_path / "out"), "../Stapel scan")
    assert [name for _, name in written] == [
        "Stapel scan_part01of03.pdf",
        "Stapel scan_part02of03.pdf",
        "Stapel scan_part03of03.pdf",
    ]
    assert [len(PdfReader(path).pages) for path, _ in written] == [2, 1, 1]
    for path, _ in written:
        assert path.startswith(str(tmp_path / "out"))


@pytest.mark.unit
@pytest.mark.requires_db
def test_split_applied_queues_each_part(db_session, scan, task_env):
    delay = task_env
    with patch("app.tasks.split_on_ingest.analyse_pdf", return_value=_proposed([(0, 1), (2, 2), (3, 4)])) as analyse:
        result = _run(scan.id)

    assert analyse.call_args.kwargs["ai_votes"] == 2

    assert result == {"status": "applied", "file_id": scan.id, "parts": 3}
    assert delay.call_count == 3
    for call in delay.call_args_list:
        assert call.kwargs["split_parent_id"] == scan.id
        assert call.kwargs["owner_id"] == "owner-1"
        assert "file_id" not in call.kwargs
    pages = [len(PdfReader(call.args[0]).pages) for call in delay.call_args_list]
    assert pages == [2, 1, 2]

    db_session.expire_all()
    row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan.id).one()
    assert row.status == "applied"
    step = db_session.query(FileProcessingStep).filter_by(file_id=scan.id).one()
    assert step.status == "skipped"
    assert "3 documents" in step.error_message


@pytest.mark.unit
@pytest.mark.requires_db
@pytest.mark.parametrize(
    "values",
    [
        {"status": "single", "page_count": 5, "part_count": 1, "confidence": 1.0},
        {"status": "needs_review", "page_count": 5, "part_count": 2, "confidence": 0.4},
        _proposed([(0, 4)]),
    ],
)
def test_single_or_unclear_continues_in_one_piece(db_session, scan, task_env, values):
    delay = task_env
    with patch("app.tasks.split_on_ingest.analyse_pdf", return_value=values):
        result = _run(scan.id)

    assert result["status"] == "single"
    delay.assert_called_once()
    assert delay.call_args.kwargs["file_id"] == scan.id
    assert delay.call_args.kwargs["split_checked"] is True
    db_session.expire_all()
    row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan.id).one()
    assert row.status == values["status"]


@pytest.mark.unit
@pytest.mark.requires_db
def test_analysis_error_never_loses_the_scan(db_session, scan, task_env):
    delay = task_env
    with patch("app.tasks.split_on_ingest.analyse_pdf", side_effect=RuntimeError("boom")):
        result = _run(scan.id)

    assert result["check"] == "error"
    assert delay.call_args.kwargs["split_checked"] is True
    db_session.expire_all()
    assert db_session.query(DocumentSplitProposal).filter_by(file_id=scan.id).one().status == "error"


@pytest.mark.unit
@pytest.mark.requires_db
def test_write_failure_falls_back_to_one_piece(db_session, scan, task_env):
    delay = task_env
    with (
        patch("app.tasks.split_on_ingest.analyse_pdf", return_value=_proposed([(0, 1), (2, 4)])),
        patch("app.tasks.split_on_ingest.write_parts", side_effect=OSError("disk full")),
    ):
        result = _run(scan.id)

    assert result["check"] == "needs_review"
    delay.assert_called_once()
    assert delay.call_args.kwargs["split_checked"] is True
    db_session.expire_all()
    row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan.id).one()
    assert row.status == "needs_review"
    assert row.detail.startswith("write_failed")


@pytest.mark.unit
@pytest.mark.requires_db
def test_missing_original_is_reported(db_session, scan, task_env, tmp_path):
    scan.original_file_path = str(tmp_path / "gone.pdf")
    db_session.commit()
    assert _run(scan.id)["status"] == "missing"
    task_env.assert_not_called()


# --- process_document hook -------------------------------------------------


def _run_process_document(db_session, tmp_path, pdf, *, enabled=True, **kwargs):
    from app.tasks.process_document import process_document

    with (
        patch("app.tasks.process_document.SessionLocal") as session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split_delay,
        patch("app.tasks.process_document.extract_metadata_with_gpt") as extract,
        patch("app.tasks.process_document.process_with_ocr") as ocr,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_settings.default_owner_id = None
        mock_settings.enable_deduplication = False
        mock_settings.vector_index_enabled = False
        mock_settings.split_on_ingest_enabled = enabled
        session_local.return_value.__enter__.return_value = db_session
        session_local.return_value.__exit__.return_value = None
        result = process_document.run(str(pdf), **kwargs)
    return result, split_delay, extract, ocr


@pytest.mark.unit
@pytest.mark.requires_db
def test_new_multi_page_pdf_goes_to_split_check(db_session, tmp_path):
    pdf = tmp_path / "upload.pdf"
    _make_pdf(pdf, ["eins", "zwei"])
    result, split_delay, extract, ocr = _run_process_document(db_session, tmp_path, pdf)
    assert result["status"] == "Queued for split check"
    split_delay.assert_called_once()
    assert split_delay.call_args.args[0] == result["file_id"]
    extract.delay.assert_not_called()
    ocr.delay.assert_not_called()


@pytest.mark.unit
@pytest.mark.requires_db
@pytest.mark.parametrize(
    ("pages", "enabled", "kwargs"),
    [
        (["eins", "zwei"], False, {}),
        (["eins"], True, {}),
        (["eins", "zwei"], True, {"split_parent_id": 7}),
    ],
)
def test_split_check_is_skipped(db_session, tmp_path, pages, enabled, kwargs):
    pdf = tmp_path / "upload.pdf"
    _make_pdf(pdf, pages)
    result, split_delay, _, _ = _run_process_document(db_session, tmp_path, pdf, enabled=enabled, **kwargs)
    assert result.get("status") != "Queued for split check"
    split_delay.assert_not_called()
    if "split_parent_id" in kwargs:
        record = db_session.query(FileRecord).filter_by(id=result["file_id"]).one()
        assert record.split_parent_id == 7


@pytest.mark.unit
@pytest.mark.requires_db
def test_fresh_intake_record_goes_to_split_check(db_session, tmp_path):
    """IMAP and bulk intake create the record first; the scan is still new and must be checked."""
    pdf = tmp_path / "scan.pdf"
    _make_pdf(pdf, ["eins", "zwei"])
    first, _, _, _ = _run_process_document(db_session, tmp_path, pdf, enabled=False)
    plain, split_delay, _, _ = _run_process_document(db_session, tmp_path, pdf, file_id=first["file_id"])
    assert plain.get("status") != "Queued for split check"
    split_delay.assert_not_called()

    fresh, split_delay, _, _ = _run_process_document(
        db_session, tmp_path, pdf, file_id=first["file_id"], fresh_intake=True
    )
    assert fresh["status"] == "Queued for split check"
    split_delay.assert_called_once()


@pytest.mark.unit
@pytest.mark.requires_db
def test_fresh_intake_retry_does_not_check_twice(db_session, tmp_path):
    pdf = tmp_path / "scan.pdf"
    _make_pdf(pdf, ["eins", "zwei"])
    first, _, _, _ = _run_process_document(db_session, tmp_path, pdf, enabled=False)
    db_session.add(DocumentSplitProposal(file_id=first["file_id"], status="single", detector_version=2))
    db_session.commit()
    again, split_delay, _, _ = _run_process_document(
        db_session, tmp_path, pdf, file_id=first["file_id"], fresh_intake=True
    )
    assert again.get("status") != "Queued for split check"
    split_delay.assert_not_called()


@pytest.mark.unit
@pytest.mark.requires_db
def test_reprocessing_skips_split_check(db_session, tmp_path):
    pdf = tmp_path / "upload.pdf"
    _make_pdf(pdf, ["eins", "zwei"])
    first, _, _, _ = _run_process_document(db_session, tmp_path, pdf)
    again, split_delay, _, _ = _run_process_document(
        db_session, tmp_path, pdf, file_id=first["file_id"], split_checked=True
    )
    assert again.get("status") != "Queued for split check"
    split_delay.assert_not_called()


@pytest.mark.unit
@pytest.mark.requires_db
def test_low_confidence_proposal_stays_whole_for_review(db_session, scan, task_env):
    delay = task_env
    values = {**_proposed([(0, 1), (2, 4)]), "confidence": 0.7}
    with patch("app.tasks.split_on_ingest.analyse_pdf", return_value=values):
        result = _run(scan.id)

    assert result["status"] == "single"
    delay.assert_called_once()
    assert delay.call_args.kwargs["split_checked"] is True
    db_session.expire_all()
    row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan.id).one()
    assert row.status == "needs_review"
    assert row.detail == "below_ingest_threshold:ai"
    assert json.loads(row.parts)["parts"]


# --- durability ------------------------------------------------------------


def _row(db_session, file_id):
    db_session.expire_all()
    return db_session.query(DocumentSplitProposal).filter_by(file_id=file_id).one()


@pytest.mark.unit
@pytest.mark.requires_db
def test_applied_only_after_every_part_is_queued(db_session, scan, task_env, tmp_path):
    delay = task_env
    delay.side_effect = [None, ConnectionError("broker down")]
    with (
        patch("app.tasks.split_on_ingest.analyse_pdf", return_value=_proposed([(0, 1), (2, 2), (3, 4)])),
        pytest.raises(ConnectionError),
    ):
        _run(scan.id)

    row = _row(db_session, scan.id)
    assert row.status == "applying"
    queued = [p["queued"] for p in json.loads(row.parts)["ingest"]["parts"]]
    assert queued == [True, False, False]
    step = db_session.query(FileProcessingStep).filter_by(file_id=scan.id).one()
    assert step.status == "pending"

    # The retry resumes without checking again and queues only the missing parts.
    delay.reset_mock()
    delay.side_effect = None
    with patch("app.tasks.split_on_ingest.analyse_pdf") as analyse:
        from app.tasks.split_on_ingest import split_incoming_document

        result = split_incoming_document.run(scan.id)
    analyse.assert_not_called()
    assert result == {"status": "applied", "file_id": scan.id, "parts": 3}
    assert delay.call_count == 2
    assert all(call.kwargs["owner_id"] == "owner-1" for call in delay.call_args_list)
    assert _row(db_session, scan.id).status == "applied"

    # A third run changes nothing.
    delay.reset_mock()
    assert _run(scan.id)["status"] == "applied"
    delay.assert_not_called()


@pytest.mark.unit
@pytest.mark.requires_db
def test_resume_skips_parts_that_already_have_a_record(db_session, scan, task_env):
    delay = task_env
    delay.side_effect = ConnectionError("broker down")
    with (
        patch("app.tasks.split_on_ingest.analyse_pdf", return_value=_proposed([(0, 1), (2, 4)])),
        pytest.raises(ConnectionError),
    ):
        _run(scan.id)
    first = json.loads(_row(db_session, scan.id).parts)["ingest"]["parts"][0]
    # The broker took the message before the failure: its child record exists.
    db_session.add(
        FileRecord(
            filehash="child", original_filename=first["name"], local_filename="x", file_size=1, split_parent_id=scan.id
        )
    )
    db_session.commit()

    delay.reset_mock()
    delay.side_effect = None
    assert _run(scan.id)["status"] == "applied"
    assert delay.call_count == 1
    assert delay.call_args.args[1] != first["name"]


@pytest.mark.unit
@pytest.mark.requires_db
def test_one_piece_hand_off_failure_keeps_the_outbox_marker(db_session, scan, task_env):
    delay = task_env
    delay.side_effect = ConnectionError("broker down")
    with (
        patch("app.tasks.split_on_ingest.analyse_pdf", return_value={"status": "single", "page_count": 5}),
        pytest.raises(ConnectionError),
    ):
        _run(scan.id)
    row = _row(db_session, scan.id)
    assert row.status == "checking"
    assert json.loads(row.parts)["ingest"]["owner_id"] == "owner-1"


@pytest.mark.unit
@pytest.mark.requires_db
def test_sweep_resumes_stalled_scans_and_removes_used_parts(db_session, scan, task_env, tmp_path):
    from datetime import datetime, timedelta, timezone

    from app.tasks.split_on_ingest import resume_stalled_splits

    with patch("app.tasks.split_on_ingest.analyse_pdf", return_value=_proposed([(0, 1), (2, 4)])):
        _run(scan.id)
    row = _row(db_session, scan.id)
    ingest = json.loads(row.parts)["ingest"]
    assert row.status == "applied"
    for part in ingest["parts"]:
        original = tmp_path / f"orig-{part['name']}"
        original.write_bytes(b"%PDF")
        db_session.add(
            FileRecord(
                filehash=part["name"],
                original_filename=part["name"],
                original_file_path=str(original),
                local_filename=str(original),
                file_size=1,
                split_parent_id=scan.id,
            )
        )
    stalled = FileRecord(filehash="stalled", original_filename="s.pdf", local_filename="s", file_size=1)
    fresh = FileRecord(filehash="fresh", original_filename="f.pdf", local_filename="f", file_size=1)
    db_session.add_all([stalled, fresh])
    db_session.commit()
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    db_session.add_all(
        [
            DocumentSplitProposal(file_id=stalled.id, status="checking", detector_version=2, updated_at=old),
            DocumentSplitProposal(file_id=fresh.id, status="applying", detector_version=2),
        ]
    )
    db_session.commit()

    with patch("app.tasks.split_on_ingest.split_incoming_document.delay") as resume:
        result = resume_stalled_splits.run()

    assert result == {"resumed": 1, "cleaned": 1}
    resume.assert_called_once_with(stalled.id)
    import os

    assert not os.path.exists(ingest["dir"])
    assert json.loads(_row(db_session, scan.id).parts)["ingest"]["cleaned"] is True


@pytest.mark.unit
@pytest.mark.requires_db
def test_sweep_keeps_parts_until_every_child_has_its_original(db_session, scan, task_env):
    from app.tasks.split_on_ingest import resume_stalled_splits

    with patch("app.tasks.split_on_ingest.analyse_pdf", return_value=_proposed([(0, 1), (2, 4)])):
        _run(scan.id)
    ingest = json.loads(_row(db_session, scan.id).parts)["ingest"]
    with patch("app.tasks.split_on_ingest.split_incoming_document.delay"):
        assert resume_stalled_splits.run()["cleaned"] == 0
    import os

    assert all(os.path.exists(p["path"]) for p in ingest["parts"])


@pytest.mark.unit
@pytest.mark.requires_db
def test_parts_carry_the_sheet_in_front_of_them(db_session, scan, task_env):
    """#1487: each part is handed on with the separator sheet directly before it."""
    delay = task_env
    values = _proposed([(0, 1), (3, 4)])
    data = json.loads(values["parts"])
    data["skipped_pages"] = [2]
    data["separator_codes"] = {"2": "sheetJULIA01"}
    values["parts"] = json.dumps(data)
    with patch("app.tasks.split_on_ingest.analyse_pdf", return_value=values):
        _run(scan.id)
    assert [call.kwargs["recipient_sheet_id"] for call in delay.call_args_list] == [None, "sheetJULIA01"]


@pytest.mark.unit
@pytest.mark.requires_db
def test_single_document_behind_a_sheet_records_its_recipient(db_session, scan, task_env):
    values = {
        "status": "single",
        "page_count": 5,
        "part_count": 1,
        "confidence": 1.0,
        "parts": json.dumps(
            {"parts": [{"start_page": 1, "end_page": 4}], "skipped_pages": [0], "separator_codes": {"0": "S1"}}
        ),
    }
    with (
        patch("app.tasks.split_on_ingest.analyse_pdf", return_value=values),
        patch("app.tasks.split_on_ingest.add_sheet_recipient") as add,
    ):
        _run(scan.id)
    assert add.call_args.args[1:] == (scan.id, "S1", "owner-1")


@pytest.mark.unit
@pytest.mark.requires_db
def test_single_document_follows_the_owner_a_sheet_gave_it(db_session, scan, task_env):
    """A Tribe inbox scan behind a person sheet is processed for its new owner."""
    delay = task_env
    values = {
        "status": "single",
        "page_count": 5,
        "part_count": 1,
        "confidence": 1.0,
        "parts": json.dumps(
            {"parts": [{"start_page": 1, "end_page": 4}], "skipped_pages": [0], "separator_codes": {"0": "S1"}}
        ),
    }

    def _give_to_julia(db, file_id, sheet_id, owner):
        db.get(FileRecord, file_id).owner_id = "julia"
        return "julia"

    with (
        patch("app.tasks.split_on_ingest.analyse_pdf", return_value=values),
        patch("app.tasks.split_on_ingest.add_sheet_recipient", side_effect=_give_to_julia),
    ):
        _run(scan.id)
    assert delay.call_args.kwargs["owner_id"] == "julia"


def _letter(number: int) -> Image.Image:
    page = Image.new("L", (620, 877), 255)
    ImageDraw.Draw(page).text((65, 110), f"Synthetic letter {number}", fill=0)
    return page


def _scanned_sheet(sheet_id: str, angle: int) -> Image.Image:
    page = render_sheet(sheet_id, footer="Synthetic test").convert("L").resize((620, 877))
    return page.rotate(angle, Image.Resampling.BICUBIC, fillcolor=255).filter(ImageFilter.GaussianBlur(0.8))


@pytest.mark.integration
def test_inverted_recipient_sheets_survive_analysis_and_ingest(client, db_session, scan, task_env, monkeypatch, caplog):
    """Rehearse a 75 dpi scan with no OCR or text layer, including a skewed sheet."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "owner-1"})
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "split_page_ocr_enabled", False)
    scan.tenant_id, scan.tribe_id = ensure_personal_scope(db_session, scan.owner_id)
    db_session.commit()
    pages = [
        _letter(1),
        _scanned_sheet("SYNTHSEP0001", 180),
        _letter(2),
        _scanned_sheet("SYNTHSEP0002", 182),
        _letter(3),
    ]
    pages[0].save(
        scan.original_file_path, format="PDF", resolution=75, quality=30, save_all=True, append_images=pages[1:]
    )
    with patch("app.tasks.document_split.ai_split") as ai:
        result = _run(scan.id)
    ai.assert_not_called()
    assert result == {"status": "applied", "file_id": scan.id, "parts": 3}
    calls = task_env.call_args_list
    assert [call.kwargs["recipient_sheet_id"] for call in calls] == [None, "SYNTHSEP0001", "SYNTHSEP0002"]
    original = PdfReader(scan.original_file_path)
    for call, page in zip(calls, (0, 2, 4), strict=True):
        part = PdfReader(call.args[0])
        assert len(part.pages) == 1
        assert part.pages[0].images[0].data == original.pages[page].images[0].data

    row = _row(db_session, scan.id)
    assert "SYNTHSEP0002" in row.parts  # Needed to resume interrupted handoffs.
    response = client.get(f"/api/files/{scan.id}/split-proposal")
    assert response.status_code == 200
    proposal = response.json()["proposal"]
    assert proposal["skipped_pages"] == [1, 3]
    assert "ingest" not in proposal
    assert "SYNTHSEP" not in json.dumps(proposal)
    assert "SYNTHSEP" not in caplog.text


@pytest.mark.integration
@pytest.mark.parametrize("printed_by", ["owner-1", "recipient"])
def test_single_letter_after_personalized_sheet_stays_whole(db_session, scan, task_env, monkeypatch, printed_by):
    """A personal scan may use a sheet from a shared Tribe the owner belongs to."""
    monkeypatch.setattr(settings, "split_page_ocr_enabled", False)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    scan.tenant_id, scan.tribe_id = ensure_personal_scope(db_session, scan.owner_id)
    scan.is_private = True
    db_session.add(Tribe(id="shared", name="Synthetic Tribe", tenant_id=scan.tenant_id))
    db_session.flush()
    for member in (scan.owner_id, "recipient"):
        ensure_tribe_membership(db_session, tenant_id=scan.tenant_id, tribe_id="shared", user_id=member)
    db_session.add(
        SeparatorSheet(
            id="SYNTHSEP0001",
            tenant_id=scan.tenant_id,
            tribe_id="shared",
            created_by=printed_by,
            recipient_id="recipient",
        )
    )
    db_session.commit()
    _scanned_sheet("SYNTHSEP0001", 180).save(
        scan.original_file_path, format="PDF", resolution=75, save_all=True, append_images=[_letter(1)]
    )
    assert _run(scan.id)["status"] == "single"
    task_env.assert_called_once()
    assert task_env.call_args.kwargs["file_id"] == scan.id
    assert len(PdfReader(scan.original_file_path).pages) == 2
    db_session.expire_all()
    assert scan.owner_id == "owner-1"
    assert delivery_recipients(db_session, scan.id) == (["recipient"] if printed_by == scan.owner_id else [])
    assert "SYNTHSEP" not in _row(db_session, scan.id).parts


@pytest.mark.unit
@pytest.mark.requires_db
@pytest.mark.parametrize("keep", [True, False])
def test_whole_scan_is_read_as_well_when_the_person_keeps_it(db_session, scan, task_env, keep):
    proposal = {**_proposed([(0, 1), (2, 4)]), "status": "applying"}
    db_session.add(DocumentSplitProposal(file_id=scan.id, detector_version=2, keep_whole=keep, **proposal))
    db_session.commit()
    row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan.id).one()
    row.parts = json.dumps({**json.loads(row.parts), "ingest": {"manual": True, "owner_id": "owner-1", "parts": []}})
    facts = {
        source: DocumentFact(file_id=scan.id, owner_id="owner-1", kind="payment_due", label="Rent", source=source)
        for source in ("ai", "user")
    }
    db_session.add_all(facts.values())
    db_session.commit()

    assert _run(scan.id)["status"] == "applied"

    whole = [call for call in task_env.call_args_list if call.kwargs.get("file_id") == scan.id]
    assert len(whole) == keep
    assert task_env.call_count == 2 + keep
    db_session.expire_all()
    # The letters bring the payment again; what a person entered stays.
    assert (facts["ai"].status, facts["user"].status) == ("dismissed", "open")


@pytest.mark.unit
@pytest.mark.requires_db
def test_split_scan_gets_no_dates_and_tax_entries_of_its_own(db_session, scan):
    from app.tasks import extract_metadata_with_gpt as extract

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    fact = {"kind": "payment_due", "due_date": "2099-01-01", "amount_cents": 100, "currency": "EUR", "label": "Rent"}
    row = DocumentSplitProposal(file_id=scan.id, detector_version=2, status="applied")
    db_session.add(row)
    db_session.commit()
    with patch.object(extract, "SessionLocal", factory), patch.object(extract, "replace_ai_items") as tax:
        extract._store_facts(scan.id, {}, [fact])
        extract._store_tax(scan.id, {}, None)
        assert db_session.query(DocumentFact).count() == 0
        tax.assert_not_called()
        row.status = "needs_review"
        db_session.commit()
        extract._store_facts(scan.id, {}, [fact])
        extract._store_tax(scan.id, {}, None)
        assert db_session.query(DocumentFact).count() == 1
        tax.assert_called_once()
