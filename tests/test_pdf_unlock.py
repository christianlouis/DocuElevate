"""Synthetic protected PDFs, mocked task publication, and real per-account limits."""

import asyncio
import json
import os
import shutil
from pathlib import Path
from unittest.mock import Mock, patch

import pikepdf
import pytest
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileProcessingStep, FileRecord, ProcessingLog
from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf
from app.tasks.finalize_document_storage import finalize_document_storage
from app.tasks.process_document import process_document
from app.utils.file_operations import hash_file
from app.utils.pdf_security import ENCRYPTED_PDF_MESSAGE
from app.utils.pdf_unlock import PdfNotEncryptedError, WrongPdfPasswordError, unlock_pdf
from app.utils.tribe_scope import ensure_document_scope

SECRET = "secret"  # Test PDFs only.
PAYLOAD = {"password": SECRET}
BATCH = "/api/files/unlock-batch"
FINALIZE = "app.tasks.finalize_document_storage."


def _pdf(path: Path, password: str | None = SECRET) -> None:
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        encryption = pikepdf.Encryption(owner="test-owner", user=password) if password else False
        pdf.save(path, encryption=encryption)


def _record(db: Session, name: str, owner: str = "alice", password: str | None = SECRET) -> FileRecord:
    source = Path(settings.workdir) / "original" / name
    _pdf(source, password)
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=hash_file(source),
        original_filename="letter.pdf",
        original_file_path=str(source),
        local_filename=str(source),
        file_size=source.stat().st_size,
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
    )
    db.add(record)
    db.flush()
    db.add(
        FileProcessingStep(
            file_id=record.id, step_name="check_text", status="failure", error_message=ENCRYPTED_PDF_MESSAGE
        )
    )
    db.commit()
    return record


def _url(record: FileRecord) -> str:
    return f"/api/files/{record.id}/unlock"


@pytest.fixture
def locked(db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FileRecord:
    (tmp_path / "original").mkdir()
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    limiter = FixedWindowRateLimiter(MemoryStorage())
    monkeypatch.setattr("app.api.files._get_auth_limiter", lambda: limiter)
    monkeypatch.setattr("app.api.files.invalidate_attention_counts", Mock())
    return _record(db_session, "protected.pdf")


def test_unlock_pdf(tmp_path: Path) -> None:
    source, target = tmp_path / "source.pdf", tmp_path / "output.pdf"
    _pdf(source)
    before = source.read_bytes()
    with pytest.raises(WrongPdfPasswordError):
        unlock_pdf(str(source), "wrong", str(target))
    assert not target.exists()
    unlock_pdf(str(source), SECRET, str(target))
    with pikepdf.open(target) as pdf:
        assert not pdf.is_encrypted and len(pdf.pages) == 1
    assert source.read_bytes() == before
    with pytest.raises(ValueError):
        unlock_pdf(str(tmp_path / "missing.pdf"), SECRET, str(source))
    with pytest.raises(PdfNotEncryptedError):
        unlock_pdf(str(target), "", str(source))
    target.write_bytes(b"not a PDF")
    with pytest.raises(ValueError):
        unlock_pdf(str(target), SECRET, str(source))
    assert source.read_bytes() == before


def test_unlock_and_retry_conflict(
    client: TestClient, db_session: Session, locked: FileRecord, caplog: pytest.LogCaptureFixture
) -> None:
    source = Path(locked.original_file_path)
    target = source.with_suffix(".unlocked.pdf")
    digest = locked.filehash

    def publish(path: str, **kwargs: object) -> Mock:
        # A fresh transaction sees the completed copy before broker publication.
        with Session(db_session.get_bind()) as check:
            assert check.get(FileRecord, locked.id).original_file_path == path
        with pikepdf.open(path) as pdf:
            assert not pdf.is_encrypted
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return Mock(id="unlock-task")

    with patch.object(process_document, "delay", side_effect=publish) as send:
        result = client.post(_url(locked), json=PAYLOAD)
        assert result.status_code == 200
        assert result.json() == {"status": "queued", "file_id": locked.id, "task_id": "unlock-task"}
        assert client.post(_url(locked), json=PAYLOAD).status_code == 409
        send.assert_called_once_with(str(target), original_filename="letter.pdf", file_id=locked.id)
    db_session.refresh(locked)
    assert locked.original_file_path == str(target)
    assert locked.file_size == target.stat().st_size
    assert hash_file(source) == locked.filehash == digest
    assert SECRET not in result.text and SECRET not in caplog.text
    for log in db_session.query(ProcessingLog).filter_by(file_id=locked.id):
        assert SECRET not in f"{log.message} {log.detail}"


@pytest.mark.parametrize(
    "payload",
    [
        {"password": ""},
        {"password": SECRET * 50},
        {"password": {"value": SECRET}},
        {"unrecognized": SECRET},
        [SECRET],
        {"password": SECRET, "file_ids": [SECRET]},
        {"password": SECRET, "file_ids": [True]},
        {"password": SECRET, "file_ids": list(range(1, 202))},
    ],
)
def test_validation_never_echoes_credentials(
    client: TestClient, locked: FileRecord, caplog: pytest.LogCaptureFixture, payload: object
) -> None:
    for url in (_url(locked), BATCH):
        for content in (json.dumps(payload), '{"password":"' + SECRET):
            response = client.post(url, content=content, headers={"Content-Type": "application/json"})
            assert response.status_code == 422
            assert SECRET not in response.text
    assert SECRET not in caplog.text


def test_wrong_password_and_parser_error_are_redacted(
    client: TestClient, locked: FileRecord, caplog: pytest.LogCaptureFixture
) -> None:
    wrong = "one-time-test-input"
    response = client.post(_url(locked), json={"password": wrong})
    assert response.status_code == 422
    assert response.json() == {"detail": "The password is not correct."}
    with patch("app.utils.pdf_unlock.pikepdf.open", side_effect=RuntimeError(wrong)):
        response = client.post(_url(locked), json={"password": wrong})
        assert response.status_code == 400
    assert wrong not in response.text and wrong not in caplog.text


def test_german_unlock_guidance(client: TestClient, locked: FileRecord) -> None:
    headers = {"Accept-Language": "de"}
    page = client.get("/attention/failed", headers=headers)
    assert "PDF-Passwort" in page.text and "Gib das Passwort ein" in page.text
    summary = client.get(f"/files/{locked.id}", headers=headers)
    assert "PDF-Passwort" in summary.text and "Entsperren" in summary.text
    assert "Enter the password" not in summary.text
    response = client.post(_url(locked), json={"password": "no"}, headers=headers)
    assert response.status_code == 422 and response.json()["detail"] == "Das Passwort ist falsch."


def test_scope_and_authentication(
    client: TestClient, locked: FileRecord, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = _record(db_session, "other.pdf", owner="bob")
    with patch("app.api.files.unlock_pdf") as decrypt:
        assert client.post(_url(other), json=PAYLOAD).status_code == 404
        assert client.post(BATCH, json={**PAYLOAD, "file_ids": [locked.id, other.id]}).status_code == 404
        with patch("app.api.files.has_file_role", return_value=False):
            assert client.post(_url(locked), json=PAYLOAD).status_code == 404
        monkeypatch.setattr(settings, "auth_enabled", True)
        monkeypatch.setattr("app.auth.get_current_user", lambda request: None)
        assert client.post(_url(locked), json=PAYLOAD).status_code == 401
        assert client.post(BATCH, json=PAYLOAD).status_code == 401
        decrypt.assert_not_called()


def test_login_denial_cannot_be_used_as_validated_body(client: TestClient, locked: FileRecord) -> None:
    from app import auth
    from app.api import files

    # Test configuration loads routes with auth off. Exercise the real
    # decorator's 401 response without changing other routes or middleware.
    with (
        patch.object(auth, "AUTH_ENABLED", True),
        patch.object(files, "_read_unlock_body", auth.require_login(files._read_unlock_body)),
        patch.object(files, "unlock_pdf") as decrypt,
    ):
        for path in (_url(locked), BATCH):
            assert client.post(path, json=PAYLOAD).status_code == 401
    decrypt.assert_not_called()


def test_limits_and_missing_source(
    client: TestClient, db_session: Session, locked: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = _record(db_session, "plain.pdf", password=None)
    assert client.post(_url(plain), json=PAYLOAD).status_code == 409
    monkeypatch.setattr(settings, "max_upload_size", 1)
    assert client.post(_url(locked), json=PAYLOAD).status_code == 413
    Path(locked.original_file_path).unlink()
    assert client.post(_url(locked), json=PAYLOAD).status_code == 400


def test_source_and_target_are_confined_to_storage(
    client: TestClient, db_session: Session, locked: FileRecord, tmp_path_factory: pytest.TempPathFactory
) -> None:
    source = Path(locked.original_file_path)
    outside = tmp_path_factory.mktemp("outside") / "other.pdf"
    source.rename(outside)
    source.symlink_to(outside)
    assert client.post(_url(locked), json=PAYLOAD).status_code == 400
    source.unlink()
    locked.original_file_path = str(outside)
    db_session.commit()
    assert client.post(_url(locked), json=PAYLOAD).status_code == 400
    shutil.copyfile(outside, source)
    locked.original_file_path = str(source)
    db_session.commit()
    source.with_suffix(".unlocked.pdf").symlink_to(outside)
    assert client.post(_url(locked), json=PAYLOAD).status_code == 409
    assert outside.read_bytes() == source.read_bytes()


def test_another_publisher_cannot_be_overwritten(client: TestClient, locked: FileRecord, db_session: Session) -> None:
    source = Path(locked.original_file_path)
    target = source.with_suffix(".unlocked.pdf")
    link = os.link

    def race(temporary: Path, destination: Path) -> None:
        destination.write_bytes(b"already published")
        link(temporary, destination)

    with patch("app.utils.pdf_unlock.os.link", side_effect=race), patch.object(process_document, "delay") as send:
        assert client.post(_url(locked), json=PAYLOAD).status_code == 409
    send.assert_not_called()
    db_session.refresh(locked)
    assert locked.original_file_path == str(source) and target.read_bytes() == b"already published"
    assert set(source.parent.iterdir()) == {source, target}


def test_missing_original_uses_stored_working_copy_only(
    client: TestClient, locked: FileRecord, db_session: Session
) -> None:
    source = Path(locked.original_file_path)
    fallback = Path(settings.workdir) / "tmp" / "working.pdf"
    fallback.parent.mkdir()
    source.rename(fallback)
    locked.local_filename = str(fallback)
    locked.original_filename = "../outside.pdf"
    db_session.commit()
    with patch.object(process_document, "delay", return_value=Mock(id="unlock-task")):
        assert client.post(_url(locked), json=PAYLOAD).status_code == 200
    db_session.refresh(locked)
    assert Path(locked.original_file_path) == source.parent / "working.unlocked.pdf"
    assert hash_file(fallback) == locked.filehash


@pytest.mark.parametrize("operation", ["os.fsync", "os.link"])
def test_write_failure_preserves_record(
    client: TestClient, db_session: Session, locked: FileRecord, operation: str
) -> None:
    source = Path(locked.original_file_path)
    with patch("app.utils.pdf_unlock." + operation, side_effect=OSError("write failed")):
        assert client.post(_url(locked), json=PAYLOAD).status_code == 500
    db_session.refresh(locked)
    assert locked.original_file_path == str(source) and list(source.parent.iterdir()) == [source]
    assert hash_file(source) == locked.filehash


def test_broker_failure_keeps_both_and_reprocess_uses_new_copy(
    client: TestClient, db_session: Session, locked: FileRecord
) -> None:
    source = Path(locked.original_file_path)
    with patch.object(process_document, "delay", side_effect=RuntimeError("broker unavailable")):
        result = client.post(_url(locked), json=PAYLOAD)
    assert result.status_code == 503 and "Try again" in result.json()["detail"]
    db_session.refresh(locked)
    assert source.is_file() and Path(locked.original_file_path).is_file()
    assert "unlocked.pdf" in locked.original_file_path
    assert db_session.query(FileProcessingStep).filter_by(file_id=locked.id).one().status == "failure"
    page = client.get(f"/files/{locked.id}").text
    assert "already unlocked" in page and "Try again" in page
    assert 'x-ref="unlockPassword"' not in page and "pdf-unlock.js" not in page
    with patch.object(process_document, "delay", return_value=Mock(id="retry-id")) as send:
        assert client.post(f"/api/files/{locked.id}/reprocess").status_code == 200
        send.assert_called_once_with(locked.original_file_path, original_filename="letter.pdf", file_id=locked.id)


@pytest.mark.parametrize("stage", ["scan_publication", "ocr_publication", "index_pending", "index_publication"])
def test_processing_failure_or_deferral_keeps_both_files(
    client: TestClient, db_session: Session, locked: FileRecord, stage: str
) -> None:
    source = Path(locked.original_file_path)
    with patch.object(process_document, "delay", return_value=Mock(id="retry")):
        assert client.post(_url(locked), json=PAYLOAD).status_code == 200
    db_session.refresh(locked)
    target = Path(locked.original_file_path)
    before = target.read_bytes()
    with (
        patch("app.tasks.process_document.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.tasks.process_document.mark_bulk_processing"),
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.clean_scan_pages.delay", side_effect=RuntimeError("offline")) as cleanup,
        patch("app.tasks.process_document.process_with_ocr.delay", side_effect=RuntimeError("offline")) as ocr,
        patch("app.tasks.vector_index.index_document_vectors.delay", side_effect=RuntimeError("offline")) as index,
        patch.object(settings, "vector_index_enabled", True),
        patch.object(settings, "scan_cleanup_enabled", stage != "ocr_publication"),
    ):
        if stage == "index_pending":
            result = process_document.run(str(target), file_id=locked.id, index_only=True)
            assert result["status"] == "Index-first pending OCR"
        elif stage in {"scan_publication", "ocr_publication"}:
            with pytest.raises(RuntimeError, match="offline"):
                process_document.run(str(target), file_id=locked.id)
            if stage == "scan_publication":
                cleanup.assert_called_once()
                ocr.assert_not_called()
            else:
                ocr.assert_called_once()
                cleanup.assert_not_called()
        else:
            with (
                patch("pypdf.PageObject.extract_text", return_value="Text for indexing"),
                pytest.raises(RuntimeError, match="offline"),
            ):
                process_document.run(str(target), file_id=locked.id, index_only=True)
            index.assert_called_once()
    db_session.refresh(locked)
    assert hash_file(source) == locked.filehash
    assert locked.original_file_path == str(target) and target.read_bytes() == before


@pytest.mark.parametrize("explicit", [True, False])
def test_batch_only_owned_documents_and_reports_each_result(
    client: TestClient, db_session: Session, locked: FileRecord, explicit: bool
) -> None:
    other = _record(db_session, "other.pdf", password="other")
    missing = _record(db_session, "missing.pdf")
    Path(missing.original_file_path).unlink()
    foreign = _record(db_session, "foreign.pdf", owner="bob")
    plain = _record(db_session, "ignore.pdf")
    db_session.query(FileProcessingStep).filter_by(file_id=plain.id).update({"error_message": "malformed"})
    db_session.commit()
    sent = {"file_ids": [other.id, missing.id, locked.id, locked.id]} if explicit else {"file_ids": None}
    with patch.object(process_document, "apply_async", return_value=Mock(id="batch-id")) as send:
        response = client.post(BATCH, json={**PAYLOAD, **sent})
    assert response.status_code == 200
    assert response.json() == {
        "unlocked": [locked.id],
        "wrong_password": [other.id],
        "errors": [{"file_id": missing.id, "error": "The stored PDF could not be found."}],
    }
    send.assert_called_once()
    options = send.call_args.kwargs
    assert options["priority"] == 9 and options["headers"]["bulk_upload"]
    assert options["headers"]["work_list_owner"] and options["kwargs"]["file_id"] == locked.id
    assert SECRET not in repr(options)
    assert not foreign.original_file_path.endswith(".unlocked.pdf")
    assert not plain.original_file_path.endswith(".unlocked.pdf")


def test_attempt_limit_is_shared_by_single_and_batch(
    client: TestClient, db_session: Session, locked: FileRecord
) -> None:
    another = _record(db_session, "second.pdf")
    for _ in range(99):
        assert client.post(_url(locked), json={"password": "no"}).status_code == 422
    with (
        patch.object(process_document, "apply_async", return_value=Mock(id="hundredth")) as send,
        patch("app.api.files.invalidate_attention_counts") as invalidate,
    ):
        result = client.post(BATCH, json={**PAYLOAD, "file_ids": [locked.id, another.id]})
    invalidate.assert_called_once_with("alice")
    assert result.status_code == 429 and 0 < int(result.headers["Retry-After"]) <= 300
    assert result.json()["unlocked"] == [locked.id]
    assert result.json()["errors"][0]["file_id"] == another.id
    send.assert_called_once()
    assert client.post(_url(another), json=PAYLOAD).status_code == 429
    other_owner = _record(db_session, "other-account.pdf", owner="bob")
    with patch("app.auth.get_current_user", return_value={"sub": "bob"}):
        assert client.post(_url(other_owner), json={"password": "no"}).status_code == 422


def test_limiter_outage_never_attempts_a_password(client: TestClient, locked: FileRecord) -> None:
    with (
        patch("app.api.files._get_auth_limiter", side_effect=RuntimeError("unavailable")),
        patch("app.api.files.unlock_pdf") as decrypt,
    ):
        assert client.post(_url(locked), json=PAYLOAD).status_code == 503
    decrypt.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "uppercase",
        "replaced",
        "symlink",
        "held",
        "other_output",
        "changed_copy",
        "stale",
        "no_receipt",
        "malformed_output",
        "encrypted_output",
        "signed",
    ],
)
def test_only_successful_current_run_can_retire_verified_sibling(
    client: TestClient, db_session: Session, locked: FileRecord, case: str
) -> None:
    source = Path(locked.original_file_path)
    if case == "uppercase":
        source = source.rename(source.with_suffix(".PDF"))
        locked.original_file_path = str(source)
        db_session.commit()
    with patch.object(process_document, "delay", return_value=Mock(id="unlocked")):
        assert client.post(_url(locked), json=PAYLOAD).status_code == 200
    db_session.refresh(locked)
    output = Path(settings.workdir) / "processed.pdf"
    shutil.copyfile(locked.original_file_path, output)
    locked.processed_file_path = str(output)
    locked.legal_hold = case == "held"
    db_session.commit()
    if case == "replaced":
        _pdf(source, "different")
    if case == "symlink":
        other = source.with_name("another.pdf")
        source.rename(other)
        source.symlink_to(other)
    if case == "changed_copy":
        _pdf(Path(locked.original_file_path), None)
    if case == "other_output":
        output = source.parent / "stale.pdf"
        _pdf(output, None)
    if case == "stale":
        os.utime(output, (1, 1))
    if case == "no_receipt":
        db_session.query(ProcessingLog).filter_by(file_id=locked.id, step_name="unlock_pdf").delete()
        db_session.commit()
    if case == "malformed_output":
        output.write_bytes(b"not a PDF")
    if case == "encrypted_output":
        _pdf(output)

    with (
        patch(FINALIZE + "SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch(FINALIZE + "log_task_progress"),
        patch("app.utils.pdf_unlock.is_signed", return_value=case == "signed"),
        patch(FINALIZE + "apply_first_matching_privacy_rule", return_value=False),
        patch(FINALIZE + "get_configured_services_from_validator", return_value={}),
        patch(FINALIZE + "get_user_destination_count", return_value=0),
        patch(FINALIZE + "dispatch_document_destinations", side_effect=RuntimeError("offline")) as dispatch,
        patch(FINALIZE + "notify_file_processed"),
        patch(FINALIZE + "notify_user_document_processed"),
        patch("app.tasks.compute_embedding.compute_document_embedding.delay"),
        patch("app.tasks.page_completeness.check_page_completeness.delay"),
        patch.object(settings, "enable_pdfa_conversion", False),
        patch.object(settings, "document_bridge_enabled", False),
    ):
        args = (locked.local_filename, str(output), {}, locked.id)
        with pytest.raises(RuntimeError, match="offline"):
            finalize_document_storage.run(*args)
        assert source.exists()
        dispatch.side_effect = None
        assert finalize_document_storage.run(*args)["status"] == "Completed"
        assert finalize_document_storage.run(*args)["status"] == "Completed"
    assert source.exists() == (case not in {"success", "uppercase"})
    assert output.exists() and Path(locked.original_file_path).exists()


def test_filed_copy_opens_without_a_password(client: TestClient, db_session: Session, locked: FileRecord) -> None:
    source = Path(locked.original_file_path)
    with patch.object(process_document, "delay", return_value=Mock(id="unlock-task")):
        assert client.post(_url(locked), json=PAYLOAD).status_code == 200
    db_session.refresh(locked)
    work = Path(settings.workdir) / "tmp" / "working.pdf"
    work.parent.mkdir()
    shutil.copyfile(locked.original_file_path, work)
    metadata = {"filename": "filed", "document_type": "Letter", "confidence_score": 95}
    with (
        patch("app.tasks.embed_metadata_into_pdf.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.tasks.embed_metadata_into_pdf.log_task_progress"),
        patch("app.tasks.embed_metadata_into_pdf._dispatch_metadata_updated_webhook"),
        patch("app.utils.meilisearch_client.index_document"),
        patch.object(finalize_document_storage, "delay") as finalize,
    ):
        result = embed_metadata_into_pdf.run(str(work), "Synthetic text", metadata, locked.id)
    assert result["status"] == "Metadata embedded"
    finalize.assert_called_once_with(str(work), result["file"], metadata, file_id=locked.id)
    assert not work.exists() and source.is_file() and Path(locked.original_file_path).is_file()
    with pikepdf.open(result["file"]) as pdf:
        assert not pdf.is_encrypted and len(pdf.pages) == 1
    assert SECRET not in Path(result["metadata_file"]).read_text()


def test_shared_password_form_on_failed_list(client: TestClient, locked: FileRecord) -> None:
    html = client.get("/attention/failed").text
    assert html.count('type="password"') == 1
    assert 'autocomplete="off"' in html and 'maxlength="256"' in html
    assert "Unlock all 1" in html and "unlock([first()])" in html
    assert "pdf-unlock.js" in html


def test_single_password_form_in_failure_box(client: TestClient, locked: FileRecord) -> None:
    html = client.get(f"/files/{locked.id}").text
    assert html.count('type="password"') == 1
    assert 'maxlength="256" autocomplete="off"' in html and 'x-ref="unlockPassword"' in html
    assert "pdf-unlock.js" in html and '@submit.prevent="unlock()"' in html
    assert html.index("Password-protected PDFs") < html.index("PDF password") < html.index("Try again")
    assert "Unlock all" not in html
