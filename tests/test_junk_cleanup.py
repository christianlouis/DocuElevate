"""Tests for skipping and cleaning up machine-generated junk attachments."""

import datetime
import os
from email.message import EmailMessage
from unittest.mock import MagicMock, patch

import pytest

from app.models import DocumentComment, FileProcessingStep, FileRecord, InAppNotification, ProcessingLog
from app.utils.junk_attachments import is_excluded_attachment, matches_any, parse_patterns
from app.utils.junk_cleanup import purge, revert, run

pytestmark = pytest.mark.unit

DEFAULT = "u2d-desc-*.txt,SpamAssassinReport.txt,mailscanner-information.txt"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("u2d-desc-9.411003.txt", True),
        ("U2D-DESC-7.119.TXT", True),
        ("SpamAssassinReport.txt", True),
        ("../u2d-desc-1.txt", True),
        ("Rechnung u2d-desc.pdf", False),
        ("notes.txt", False),
        (None, False),
    ],
)
def test_is_excluded_attachment(filename, expected):
    assert is_excluded_attachment(filename, DEFAULT) is expected


def test_empty_setting_excludes_nothing():
    assert parse_patterns(" , \n") == ()
    assert is_excluded_attachment("u2d-desc-1.txt", "") is False


def test_mail_system_group_patterns():
    patterns = ("warning.txt", "warning[0-9]*.txt")
    assert matches_any("warning12.txt", patterns)
    assert not matches_any("warnings-guide.txt", patterns)


def test_imap_intake_skips_excluded_attachments(monkeypatch):
    from app.config import settings
    from app.tasks.imap_tasks import fetch_attachments_and_enqueue

    monkeypatch.setattr(settings, "imap_attachment_exclude_patterns", DEFAULT)
    message = EmailMessage()
    message.set_content("body")
    message.add_attachment(b"Up2Date 9.4", maintype="text", subtype="plain", filename="u2d-desc-9.4.txt")

    with (
        patch("app.tasks.imap_tasks.convert_to_pdf") as convert,
        patch("app.tasks.imap_tasks.process_document") as process,
    ):
        accepted = fetch_attachments_and_enqueue(
            message,
            effective_mime_types=frozenset({"text/plain"}),
            effective_extensions=frozenset({".txt"}),
        )
    assert accepted is False
    convert.delay.assert_not_called()
    process.delay.assert_not_called()


def _file(db, name, path=None, **kwargs):
    record = FileRecord(
        filehash=f"h-{name}-{kwargs.get('legal_hold', False)}",
        original_filename=name,
        local_filename=path or f"/nonexistent/{name}",
        processed_file_path=path,
        file_size=10,
        mime_type="text/plain",
        ocr_text="Up2Date package description",
        owner_id="owner-1",
        source_integration_id=12,
        **kwargs,
    )
    db.add(record)
    db.commit()
    return record.id


def test_dry_run_apply_revert_and_purge(db_session, tmp_path):
    workdir = tmp_path / "workdir"
    (workdir / "processed").mkdir(parents=True)
    junk_pdf = workdir / "processed" / "Up2Date.pdf"
    junk_pdf.write_bytes(b"%PDF junk")

    junk = _file(db_session, "u2d-desc-9.1.txt", path=str(junk_pdf))
    junk2 = _file(db_session, "u2d-desc-9.2.txt")
    real = _file(db_session, "Rechnung.pdf")
    held = _file(db_session, "u2d-desc-9.3.txt", legal_hold=True)
    commented = _file(db_session, "u2d-desc-9.4.txt")
    duplicate = _file(db_session, "u2d-copy.pdf", is_duplicate=True, duplicate_of_id=junk2)
    db_session.add_all(
        [
            FileProcessingStep(file_id=junk, step_name="ocr", status="success"),
            ProcessingLog(
                file_id=junk,
                step_name="ocr",
                status="success",
                message="ok",
                timestamp=datetime.datetime(2026, 11, 1, tzinfo=datetime.timezone.utc),
            ),
            ProcessingLog(file_id=real, step_name="ocr", status="success"),
            InAppNotification(owner_id="owner-1", event_type="document.processed", title="t", file_id=junk2),
            DocumentComment(file_id=commented, user_id="owner-1", body="keep"),
        ]
    )
    db_session.commit()

    with (
        patch("app.utils.junk_cleanup._workdir", return_value=os.path.realpath(workdir)),
        patch("app.utils.junk_cleanup._drop_from_search") as drop,
        patch("app.utils.junk_cleanup._reindex") as reindex,
    ):
        dry = run(db_session, groups=["sophos-up2date"])
        assert dry["mode"] == "dry-run"
        assert dry["documents"] == 2
        assert dry["disk_files"] == 1
        assert dry["skipped"] == {"legal_hold": 1, "shared_or_commented": 1}
        assert dry["dependent_rows"] == {
            "file_processing_steps": 1,
            "in_app_notifications": 1,
            "processing_logs": 1,
        }
        assert db_session.query(FileRecord).count() == 6

        applied = run(db_session, groups=["sophos-up2date"], apply_changes=True, backup_root=str(tmp_path / "runs"))
        assert applied["counts"]["documents"] == 2
        assert applied["counts"]["files_moved"] == 1
        drop.assert_called_once()
        db_session.expire_all()
        remaining = {r.id for r in db_session.query(FileRecord)}
        assert remaining == {real, held, commented, duplicate}
        assert db_session.get(FileRecord, duplicate).duplicate_of_id is None
        assert db_session.query(ProcessingLog).count() == 1
        assert not junk_pdf.exists()

        restored = revert(db_session, applied["backup"])
        assert restored["counts"]["documents"] == 2
        assert restored["counts"]["files_restored"] == 1
        reindex.assert_called_once_with(db_session, [junk, junk2])
        db_session.expire_all()
        assert {r.id for r in db_session.query(FileRecord)} == {junk, junk2, real, held, commented, duplicate}
        assert db_session.get(FileRecord, junk).original_filename == "u2d-desc-9.1.txt"
        assert db_session.get(FileRecord, junk).created_at is not None
        assert db_session.get(FileRecord, duplicate).duplicate_of_id == junk2
        assert db_session.query(ProcessingLog).count() == 2
        assert db_session.query(InAppNotification).filter_by(file_id=junk2).count() == 1
        assert junk_pdf.read_bytes() == b"%PDF junk"

        # A second revert is a no-op for rows that are already back.
        again = revert(db_session, applied["backup"])
        assert again["counts"]["documents"] == 0
        assert again["counts"]["already_present"] == 2

    assert purge(applied["backup"])["mode"] == "purge"


def test_integration_filter(db_session):
    _file(db_session, "u2d-desc-1.txt")
    other = FileRecord(
        filehash="x", original_filename="u2d-desc-2.txt", local_filename="/x", file_size=1, source_integration_id=3
    )
    db_session.add(other)
    db_session.commit()
    with patch("app.utils.junk_cleanup._workdir", return_value="/nonexistent"):
        assert run(db_session, groups=["sophos-up2date"], integration_id=12)["documents"] == 1
        assert run(db_session, groups=["sophos-up2date"])["documents"] == 2


def test_main_dry_run_and_purge(db_session, capsys, tmp_path):
    import json as _json

    from app.utils.junk_cleanup import main

    with (
        patch("app.utils.config_loader.reload_settings_from_db"),
        patch("app.utils.junk_cleanup._workdir", return_value=str(tmp_path)),
    ):
        assert main(["--group", "mail-system"]) == 0
    assert _json.loads(capsys.readouterr().out)["mode"] == "dry-run"
    (tmp_path / "run" / "files").mkdir(parents=True)
    assert main(["--purge", str(tmp_path / "run" / "rows.jsonl.gz")]) == 0
    assert not (tmp_path / "run" / "files").exists()


def test_drop_from_search_and_reindex(db_session):
    from app.utils import junk_cleanup

    client = MagicMock()
    with (
        patch("app.utils.meilisearch_client.get_meilisearch_client", return_value=client),
        patch("app.config.settings.vector_index_enabled", True),
        patch("app.utils.vector_index.QdrantVectorIndex") as qdrant,
    ):
        junk_cleanup._drop_from_search([{"id": 1, "owner_id": "o"}])
    client.get_index.return_value.delete_documents.assert_called_once_with([1])
    qdrant.return_value.delete_documents.assert_called_once_with([1], owner_id="o")

    record_id = _file(db_session, "u2d-desc-1.txt")
    db_session.get(FileRecord, record_id).ai_metadata = "not json"
    db_session.commit()
    with patch("app.utils.meilisearch_client.index_documents") as index:
        junk_cleanup._reindex(db_session, [record_id])
    assert index.call_args.args[0][0][2] == {}


def test_recently_active_documents_are_skipped(db_session):
    from app.utils.junk_cleanup import find_candidates

    busy = _file(db_session, "u2d-desc-busy.txt")
    stepping = _file(db_session, "u2d-desc-step.txt")
    idle = _file(db_session, "u2d-desc-idle.txt")
    db_session.add_all(
        [
            ProcessingLog(file_id=busy, step_name="ocr", status="in_progress"),
            FileProcessingStep(file_id=stepping, step_name="ocr", status="in_progress"),
        ]
    )
    db_session.commit()
    ids, skipped = find_candidates(db_session, ("u2d-desc-*.txt",))
    assert ids == [idle]
    assert skipped["processing_active"] == 2
