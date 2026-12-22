"""Relinking old records to originals that are still in the work directory (#1780)."""

import hashlib
import importlib
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from fpdf import FPDF
from sqlalchemy.orm import Session, sessionmaker

from app import database
from app.cli import cli
from app.config import settings
from app.models import FileRecord
from app.utils.relink_files import relink

embed_module = importlib.import_module("app.tasks.embed_metadata_into_pdf")
finalize_module = importlib.import_module("app.tasks.finalize_document_storage")
send_to_all = importlib.import_module("app.tasks.send_to_all")

_QUEUE = "app.tasks.process_document.process_document.apply_async"


@pytest.fixture(autouse=True)
def _workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_session: Session) -> None:
    sessions = sessionmaker(bind=db_session.get_bind())
    for module in (database, send_to_all, finalize_module):
        monkeypatch.setattr(module, "SessionLocal", sessions)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    (tmp_path / "tmp").mkdir()


def _record(db: Session, file_id: int, name: str, data: bytes, *, owner: str = "alice", **values: object) -> None:
    db.add(
        FileRecord(
            id=file_id,
            owner_id=owner,
            filehash=hashlib.sha256(data).hexdigest(),
            original_filename=name,
            local_filename=f"{settings.workdir}/tmp/gone-{file_id}.pdf",
            file_size=len(data),
            mime_type="application/pdf",
            **values,
        )
    )
    db.commit()


def test_dry_run_matches_only_identical_files_and_changes_nothing(db_session: Session, tmp_path: Path) -> None:
    (tmp_path / "letter.pdf").write_bytes(b"letter")
    (tmp_path / "scan.pdf").write_bytes(b"later")
    (tmp_path / "tmp" / "other.pdf").write_bytes(b"in tmp")
    _record(db_session, 1, "letter.pdf", b"letter")
    _record(db_session, 2, "scan.pdf", b"first")  # same name and size, other content
    _record(db_session, 3, "renamed.pdf", b"in tmp")  # found by size and hash
    _record(db_session, 4, "../../letter.pdf", b"nowhere")
    _record(db_session, 5, "letter.pdf", b"letter", owner="bob")
    _record(db_session, 6, "letter.pdf", b"letter", original_file_path="/archive/6.pdf")
    before = sorted(tmp_path.rglob("*"))
    with patch(_QUEUE) as queue:
        result = CliRunner().invoke(cli, ["relink-files", "--owner", "alice", "--json-output"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["dry_run"] is True
    assert report["file_ids"] == {
        "matched": [1, 3],
        "not_found": [2, 4],
        "relinked": [],
        "queued": [],
        "not_queued": [],
    }
    queue.assert_not_called()
    assert sorted(tmp_path.rglob("*")) == before
    assert db_session.query(FileRecord).filter(FileRecord.delivery_suppressed.is_(True)).count() == 0


def test_a_symlink_is_not_an_original(db_session: Session, tmp_path: Path) -> None:
    outside = tmp_path / "sub"
    outside.mkdir()
    (outside / "real.pdf").write_bytes(b"data")
    (tmp_path / "link.pdf").symlink_to(outside / "real.pdf")
    _record(db_session, 1, "link.pdf", b"data")
    assert relink("alice")["not_found"] == [1]


def test_empty_records_are_left_out(db_session: Session, tmp_path: Path) -> None:
    (tmp_path / "database.db").touch()
    _record(db_session, 1, "database.db", b"")

    assert not any(relink("alice", limit=1).values())


def test_apply_copies_links_and_respects_the_limit(db_session: Session, tmp_path: Path) -> None:
    for file_id in (1, 2, 3):
        (tmp_path / f"{file_id}.pdf").write_bytes(b"%d" % file_id)
        _record(db_session, file_id, f"{file_id}.pdf", b"%d" % file_id, ocr_text="kept" if file_id == 1 else None)
    with patch(_QUEUE) as queue:
        report = relink("alice", limit=2, process=True)
    assert report["relinked"] == [1, 2]
    assert report["queued"] == [2]  # record 1 already has text
    db_session.expire_all()
    record = db_session.get(FileRecord, 2)
    archived = Path(record.original_file_path)
    assert archived.parent == tmp_path / "original" and archived.read_bytes() == b"2"
    assert record.local_filename == str(archived) and record.delivery_suppressed is True
    assert (tmp_path / "2.pdf").exists()
    assert db_session.get(FileRecord, 3).original_file_path is None
    assert queue.call_args.kwargs["kwargs"] == {"original_filename": "2.pdf", "file_id": 2, "owner_id": "alice"}
    assert queue.call_args.kwargs["headers"]["bulk_upload"] is True
    with patch(_QUEUE):
        assert relink("alice", limit=5)["relinked"] == [3]


def test_a_failed_copy_leaves_no_file_and_no_link(db_session: Session, tmp_path: Path) -> None:
    (tmp_path / "a.pdf").write_bytes(b"a")
    _record(db_session, 1, "a.pdf", b"a")

    def broken_copy(source: Path, target: Path) -> None:
        Path(target).write_bytes(b"x")

    with patch("app.utils.relink_files.shutil.copyfile", side_effect=broken_copy), pytest.raises(OSError):
        relink("alice", limit=1)
    assert list((tmp_path / "original").iterdir()) == []
    db_session.expire_all()
    assert db_session.get(FileRecord, 1).original_file_path is None


def test_a_queue_failure_is_reported_and_keeps_the_link(db_session: Session, tmp_path: Path) -> None:
    (tmp_path / "a.pdf").write_bytes(b"a")
    _record(db_session, 1, "a.pdf", b"a")
    with patch(_QUEUE, side_effect=ConnectionError):
        report = relink("alice", limit=1, process=True)
    assert report["relinked"] == [1] and report["queued"] == [] and report["not_queued"] == [1]


def test_process_requires_apply() -> None:
    result = CliRunner().invoke(cli, ["relink-files", "--owner", "alice", "--process"])
    assert result.exit_code == 2


@pytest.mark.parametrize("suppressed", [True, False])
def test_dispatch_stops_every_delivery_of_a_relinked_record(db_session: Session, suppressed: bool) -> None:
    _record(db_session, 1, "a.pdf", b"a", delivery_suppressed=suppressed)
    user, everyone = MagicMock(), MagicMock()
    with patch.object(send_to_all, "_dispatch_recipient_copies") as copies:
        send_to_all.dispatch_document_destinations(
            "/x.pdf", owner_id="alice", file_id=1, destination_count=1, user_task=user, global_task=everyone
        )
    assert user.delay.called is not suppressed
    assert copies.called is not suppressed
    everyone.delay.assert_not_called()


def test_the_flag_also_counts_in_the_trash(db_session: Session) -> None:
    _record(db_session, 1, "a.pdf", b"a", delivery_suppressed=True, deleted_at=datetime.now(UTC))
    assert send_to_all.delivery_suppressed(1) is True


@pytest.mark.parametrize("suppressed", [True, False])
def test_finalize_sends_nothing_out_for_a_relinked_record(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, suppressed: bool
) -> None:
    _record(db_session, 1, "a.pdf", b"a", delivery_suppressed=suppressed)
    monkeypatch.setattr(settings, "document_bridge_enabled", True)
    with (
        patch.object(finalize_module, "dispatch_document_destinations") as dispatch,
        patch.object(finalize_module, "get_user_destination_count", return_value=1),
        patch.object(finalize_module, "get_configured_services_from_validator", return_value={}),
        patch.object(finalize_module, "notify_file_processed") as mail,
        patch.object(finalize_module, "notify_user_document_processed") as push,
        patch.object(finalize_module, "log_task_progress") as log,
        patch("app.tasks.document_bridge.deliver_document_bridge") as bridge,
        patch("app.tasks.compute_embedding.compute_document_embedding") as embedding,
        patch("app.tasks.page_completeness.check_page_completeness"),
        patch("app.tasks.convert_to_pdfa.convert_to_pdfa"),
    ):
        finalize_module.finalize_document_storage.__wrapped__("/a.pdf", "/b.pdf", {}, file_id=1)
    for sent in (dispatch, mail, push, bridge.delay):
        assert sent.called is not suppressed
    embedding.delay.assert_called_once_with(1)
    skipped = [entry for entry in log.call_args_list if entry.args[1:3] == ("send_to_all_destinations", "skipped")]
    assert bool(skipped) is suppressed


@pytest.mark.parametrize("suppressed", [True, False])
def test_embedding_a_relinked_record_calls_no_webhook(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suppressed: bool
) -> None:
    pdf = FPDF()
    pdf.add_page()
    pdf.output(str(tmp_path / "tmp" / "work.pdf"))
    _record(db_session, 1, "a.pdf", b"a", delivery_suppressed=suppressed)
    monkeypatch.setattr(embed_module, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(settings, "auto_translate_enabled", False)
    with (
        patch.object(embed_module, "log_task_progress"),
        patch.object(embed_module, "_dispatch_metadata_updated_webhook") as webhook,
        patch.object(embed_module.finalize_document_storage, "delay") as finalize,
        patch("app.utils.meilisearch_client.index_document") as index,
        patch("app.api.review_queue.enqueue_low_confidence_review", return_value=MagicMock(id=None)),
        patch("app.utils.attention_push.notify_attention") as push,
    ):
        embed_module.embed_metadata_into_pdf.__wrapped__("work.pdf", "Some text", {"title": "Letter"}, 1)
    assert webhook.called is not suppressed
    assert push.called is not suppressed
    index.assert_called_once()
    finalize.assert_called_once()
