"""Use real encrypted synthetic PDFs, a time-limited subprocess and mocked downstream workers."""

import json
import os
import subprocess
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pikepdf
import pytest
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileRecord, PdfPassword, ProcessingLog
from app.tasks.process_document import process_document
from app.utils import encryption, pdf_unlock
from app.utils.file_operations import hash_file
from app.utils.pdf_security import ENCRYPTED_PDF_ERROR_CODE
from app.utils.privacy_rules import SINGLE_USER_PRIVACY_OWNER

pytestmark = pytest.mark.integration
_CANDIDATE = "synthetic-pdf-input"
_TASK = "app.tasks.process_document."


def _protected(path: Path, password: str = _CANDIDATE, mb: int = 0) -> None:
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        if mb:
            pdf.Root.Payload = pdf.make_stream(b"A" * (mb * 1024 * 1024))
        pdf.save(path, encryption=pikepdf.Encryption(owner="test-owner", user=password), compress_streams=False)


def _save(db: Session, owner: str, label: str, password: str = _CANDIDATE, *, used: bool = False) -> PdfPassword:
    entry = PdfPassword(
        owner_id=owner,
        label=label,
        password_encrypted=encryption.encrypt_value(password),
        last_used_at=datetime.now(timezone.utc) if used else None,
    )
    db.add(entry)
    db.commit()
    return entry


@pytest.fixture
def downstream(tmp_path: Path, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "default_owner_id", None)
    monkeypatch.setattr(settings, "session_secret", "isolated-synthetic-encryption-test")
    monkeypatch.setattr(encryption, "_cipher_suite", None)
    monkeypatch.setattr(encryption, "_primary_cipher", None)
    monkeypatch.setattr(settings, "scan_cleanup_enabled", False)
    monkeypatch.setattr(settings, "split_on_ingest_enabled", False)
    monkeypatch.setattr(settings, "vector_index_enabled", True)
    with (
        patch(_TASK + "SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch(_TASK + "mark_bulk_processing"),
        patch(_TASK + "log_task_progress"),
        patch(_TASK + "assert_account_active"),
        patch(_TASK + "extract_metadata_with_gpt.delay"),
        patch(_TASK + "process_with_ocr.delay") as send,
        patch.object(process_document, "delay", side_effect=AssertionError("unexpected restart")),
    ):
        yield send


def _file(db: Session, result: dict) -> FileRecord:
    db.expire_all()
    return db.get(FileRecord, result["file_id"])


@pytest.mark.parametrize("forced", [False, True])
def test_unlocks_once_for_owner_and_continues(
    tmp_path: Path, db_session: Session, downstream: Mock, caplog: pytest.LogCaptureFixture, forced: bool
) -> None:
    source = tmp_path / "inbox.pdf"
    _protected(source)
    received = hash_file(source)
    entry = _save(db_session, "alice", "First account", used=True)
    unused = _save(db_session, "alice", "Second account")
    foreign = _save(db_session, "bob", "Someone else", used=True)
    encrypted = entry.password_encrypted
    reads = []
    decrypt = pdf_unlock.read_saved_password

    def observe(candidate: PdfPassword) -> str:
        reads.append(candidate.id)
        return decrypt(candidate)

    with (
        patch.object(pdf_unlock, "read_saved_password", side_effect=observe),
        patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn,
    ):
        result = process_document.run(str(source), owner_id="alice", force_cloud_ocr=forced)
    record = _file(db_session, result)
    assert reads == [entry.id, unused.id]
    assert spawn.call_count == 1
    downstream.assert_called_once()
    assert downstream.call_args.args[1] == record.id
    assert "quality_level" not in downstream.call_args.kwargs
    assert process_document.delay.call_count == 0
    assert entry.use_count == 1 and entry.last_used_at is not None
    assert foreign.use_count == unused.use_count == 0
    unlocked = Path(record.original_file_path)
    assert unlocked.name.endswith(".unlocked.pdf")
    protected = unlocked.with_name(unlocked.name.replace(".unlocked.pdf", ".pdf"))
    assert protected.is_file() and hash_file(protected) == record.filehash == received
    with pikepdf.open(unlocked) as pdf:
        assert not pdf.is_encrypted
    working = Path(record.local_filename)
    assert not working.samefile(unlocked)
    if os.name == "posix":
        assert not unlocked.stat().st_mode & 0o077
        assert not working.stat().st_mode & 0o077
    with pikepdf.open(working) as pdf:
        assert not pdf.is_encrypted
    logs = [(log.message, log.detail) for log in db_session.query(ProcessingLog).filter_by(file_id=record.id)]
    assert ("Unlocked with the saved password 'First account'", None) in logs
    exposed = str((logs, caplog.text, result, downstream.call_args, spawn.call_args))
    for secret in (_CANDIDATE, encrypted, foreign.label):
        assert secret not in exposed


@pytest.mark.parametrize("owner", ["alice", None])
def test_unowned_or_foreign_entries_never_tried(
    tmp_path: Path, db_session: Session, downstream: Mock, owner: str | None
) -> None:
    source = tmp_path / "shared.pdf"
    _protected(source)
    other = _save(db_session, "bob", "Private")
    _save(db_session, SINGLE_USER_PRIVACY_OWNER, "Single user")
    with patch.object(pdf_unlock, "_check_candidates") as check:
        result = process_document.run(str(source), owner_id=owner)
        assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
        check.assert_not_called()
        # A reprocess request cannot nominate a different account's credentials.
        original = _file(db_session, result).original_file_path
        retry = process_document.run(original, file_id=result["file_id"], owner_id="bob")
        assert retry["error_code"] == ENCRYPTED_PDF_ERROR_CODE
        check.assert_not_called()
    assert other.use_count == 0
    downstream.assert_not_called()


@pytest.mark.parametrize("record_owner", ["alice", None])
def test_single_user_fixed_owner(
    db_session: Session, tmp_path: Path, downstream: Mock, monkeypatch: pytest.MonkeyPatch, record_owner: str | None
) -> None:
    source = tmp_path / "owner.pdf"
    _protected(source)
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    local = _save(db_session, SINGLE_USER_PRIVACY_OWNER, "Local")
    other = _save(db_session, "alice", "Other", used=True)
    process_document.run(str(source), owner_id=record_owner)
    db_session.expire_all()
    assert local.use_count == 1 and other.use_count == 0
    downstream.assert_called_once()


@pytest.mark.parametrize("reason", ["disabled", "plaintext", "changed"])
def test_unusable_entries_leave_no_published_copy(
    tmp_path: Path, db_session: Session, downstream: Mock, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    source = tmp_path / "input.pdf"
    _protected(source)
    entry = _save(db_session, "alice", "Archive")
    if reason == "plaintext":
        entry.password_encrypted = _CANDIDATE
        db_session.commit()
    if reason == "changed":
        # A corrupt or rotated value cannot become a literal decryption-error password.
        entry.password_encrypted = "enc:unreadable"
        db_session.commit()
    with (
        patch.object(pdf_unlock, "is_encryption_available", return_value=reason != "disabled"),
        patch.object(subprocess, "Popen") as start,
    ):
        result = process_document.run(str(source), owner_id="alice")
        start.assert_not_called()
    assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
    original = Path(_file(db_session, result).original_file_path)
    assert list(original.parent.iterdir()) == [original]
    assert not db_session.query(ProcessingLog).filter_by(step_name="pdf_password_miss").count()
    assert _CANDIDATE not in caplog.text and entry.password_encrypted not in caplog.text
    assert entry.use_count == 0
    downstream.assert_not_called()
    if reason == "disabled":
        process_document.run(str(original), file_id=result["file_id"])
        downstream.assert_called_once()


def test_miss_cached_until_content_or_credentials_change(tmp_path: Path, db_session: Session, downstream: Mock) -> None:
    source = tmp_path / "miss.pdf"
    _protected(source)
    _save(db_session, "alice", "Wrong", "another-input")
    with patch.object(pdf_unlock, "_check_candidates", wraps=pdf_unlock._check_candidates) as check:
        result = process_document.run(str(source), owner_id="alice")
        record = _file(db_session, result)
        original = Path(record.original_file_path)
        assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
        miss = db_session.query(ProcessingLog).filter_by(file_id=record.id, step_name="pdf_password_miss").one()
        detail = json.loads(miss.detail)
        assert detail["tried"] == 1 and detail["sha256"] == hash_file(original)
        assert detail["result"] == "no saved password fits"
        assert "another-input" not in str(detail)
        process_document.run(str(original), file_id=record.id)
        check.assert_called_once()
        _protected(original, "updated-input")
        process_document.run(str(original), file_id=record.id)
        assert check.call_count == 2
        downstream.assert_not_called()
        _save(db_session, "alice", "New", "updated-input")
        process_document.run(str(original), file_id=record.id)
        assert check.call_count == 3
    downstream.assert_called_once()
    assert original.is_file()


@pytest.mark.parametrize("change", ["content", "passwords"])
def test_incomplete_check_retries_only_after_change(
    tmp_path: Path, db_session: Session, downstream: Mock, caplog: pytest.LogCaptureFixture, change: str
) -> None:
    source = tmp_path / "interrupted.pdf"
    _protected(source)
    entry = _save(db_session, "alice", "Archive")
    with patch.object(pdf_unlock, "_check_candidates", side_effect=ValueError(_CANDIDATE)) as check:
        result = process_document.run(str(source), owner_id="alice")
        record = _file(db_session, result)
        original = Path(record.original_file_path)
        retry = process_document.run(str(original), file_id=record.id)
        assert result["error_code"] == retry["error_code"] == ENCRYPTED_PDF_ERROR_CODE
        check.assert_called_once()
    downstream.assert_not_called()
    log = db_session.query(ProcessingLog).filter_by(file_id=record.id, step_name="pdf_password_miss").one()
    detail = json.loads(log.detail)
    assert detail["result"] == "saved password check incomplete" and detail["tried"] is None
    assert detail["sha256"] == hash_file(original)
    for secret in (_CANDIDATE, entry.password_encrypted):
        assert secret not in str((log.message, log.detail, caplog.text, result, retry))
    if change == "content":
        _protected(original, mb=1)
    else:
        _save(db_session, "alice", "Another", "different-input")
    process_document.run(str(original), file_id=record.id)
    downstream.assert_called_once()
    db_session.refresh(entry)
    assert entry.use_count == 1


def test_incomplete_check_never_blocks_manual_saved_unlock(
    client: TestClient, tmp_path: Path, db_session: Session, downstream: Mock
) -> None:
    source = tmp_path / "manual.pdf"
    _protected(source)
    entry = _save(db_session, "alice", "Archive")
    with patch.object(pdf_unlock, "_check_candidates", return_value=-2):
        result = process_document.run(str(source), owner_id="alice")
    assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
    downstream.assert_not_called()
    record = _file(db_session, result)
    assert db_session.query(ProcessingLog).filter_by(file_id=record.id, step_name="pdf_password_miss").count() == 1
    with (
        patch("app.auth.get_current_user", return_value={"sub": "alice"}),
        patch("app.api.files._get_auth_limiter", return_value=FixedWindowRateLimiter(MemoryStorage())),
        patch("app.api.files.invalidate_attention_counts"),
        patch.object(process_document, "delay", return_value=Mock(id="queued")) as publish,
    ):
        response = client.post(f"/api/files/{record.id}/unlock", json={"try_saved": True})
    assert response.status_code == 200
    publish.assert_called_once()
    db_session.refresh(entry)
    assert entry.use_count == 1


def test_concurrent_publication_cannot_be_overwritten_or_removed(
    tmp_path: Path, db_session: Session, downstream: Mock
) -> None:
    source = tmp_path / "input.pdf"
    _protected(source)
    received = hash_file(source)
    entry = _save(db_session, "alice", "Archive")
    publish = pdf_unlock._publish

    def race(staged: Path, target: Path) -> None:
        target.write_bytes(b"already there")
        publish(staged, target)

    with patch.object(pdf_unlock, "_publish", side_effect=race):
        result = process_document.run(str(source), owner_id="alice")
    assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
    original = Path(_file(db_session, result).original_file_path)
    assert original.with_suffix(".unlocked.pdf").read_bytes() == b"already there"
    assert received == hash_file(original)
    assert entry.use_count == 0
    downstream.assert_not_called()


@pytest.mark.parametrize("failure", ["usage", "commit", "ambiguous", "replaced"])
def test_automatic_publication_failure_has_a_safe_retry(
    tmp_path: Path, db_session: Session, downstream: Mock, failure: str
) -> None:
    source = tmp_path / "input.pdf"
    _protected(source)
    received = hash_file(source)
    entry = _save(db_session, "alice", "Archive")
    swap = pdf_unlock.swap_in_unlocked_copy

    def interrupt(db: Session, record: FileRecord, path: str, **kwargs: bool) -> str:
        if failure == "ambiguous":
            swap(db, record, path, **kwargs)
            raise TimeoutError("commit acknowledgment lost")
        if failure == "replaced":
            another = tmp_path / "another.pdf"
            another.write_bytes(b"unrelated file")
            os.replace(another, path)
        with patch.object(db, "commit", side_effect=TimeoutError("commit failed")):
            return swap(db, record, path, **kwargs)

    with (
        patch.object(pdf_unlock, "record_password_use", side_effect=RuntimeError("unavailable"))
        if failure == "usage"
        else patch.object(pdf_unlock, "swap_in_unlocked_copy", side_effect=interrupt)
    ):
        result = process_document.run(str(source), owner_id="alice")
    assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
    downstream.assert_not_called()
    record = _file(db_session, result)
    original = next(path for path in (tmp_path / "original").glob("*.pdf") if not path.name.endswith(".unlocked.pdf"))
    assert received == hash_file(original)
    target = original.with_suffix(".unlocked.pdf")
    if failure == "ambiguous":
        assert record.original_file_path == str(target) and entry.use_count == 1
        with pikepdf.open(target) as pdf:
            assert not pdf.is_encrypted
    elif failure == "replaced":
        assert record.original_file_path == str(original) and entry.use_count == 0
        assert target.read_bytes() == b"unrelated file"
        return
    else:
        assert record.original_file_path == str(original) and entry.use_count == 0
        assert not target.exists()
    process_document.run(record.original_file_path, file_id=record.id)
    downstream.assert_called_once()
    assert _file(db_session, result).original_file_path == str(target)
    assert target.is_file() and original.is_file() and entry.use_count == 1


def test_over_limit_never_checks(
    tmp_path: Path, db_session: Session, downstream: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "large.pdf"
    _protected(source, mb=2)
    _save(db_session, "alice", "Limit")
    monkeypatch.setattr(settings, "pdf_password_auto_max_mb", 1)
    with patch.object(pdf_unlock, "read_saved_password") as decrypt:
        assert process_document.run(str(source), owner_id="alice")["error_code"] == ENCRYPTED_PDF_ERROR_CODE
        decrypt.assert_not_called()
    downstream.assert_not_called()


@pytest.mark.parametrize("hang", [False, True])
def test_one_budget_and_child_is_reaped(
    tmp_path: Path, db_session: Session, downstream: Mock, monkeypatch: pytest.MonkeyPatch, hang: bool
) -> None:
    source = tmp_path / "time.pdf"
    _protected(source)
    received = hash_file(source)
    for number in range(25):
        _save(db_session, "alice", f"Entry {number}", f"wrong-{number}")
    children = []
    popen = subprocess.Popen

    def observe(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    with monkeypatch.context() as override:
        override.setattr(subprocess, "Popen", observe)
        # The budget also covers the setup before the child starts, which is slow on a busy runner.
        # Only the hanging child has to use it up; the other case ends on its own.
        override.setattr(settings, "pdf_password_auto_budget_seconds", 3 if hang else 60)
        if hang:
            stuck = tmp_path / "stuck.py"
            stuck.write_text(
                "import json, sys, time\n"
                "_, output, *_ = json.load(sys.stdin.buffer)\n"
                "with open(output, 'wb') as file: file.write(b'incomplete')\n"
                "time.sleep(120)\n"
            )
            override.setattr(pdf_unlock, "_CHECKER", stuck)
        started = time.monotonic()
        result = process_document.run(str(source), owner_id="alice")
        elapsed = time.monotonic() - started
        record = _file(db_session, result)
        retry = process_document.run(record.original_file_path, file_id=record.id)
        assert retry["error_code"] == ENCRYPTED_PDF_ERROR_CODE
    assert len(children) == 1 and children[0].poll() is not None
    log = db_session.query(ProcessingLog).filter_by(file_id=record.id, step_name="pdf_password_miss").one()
    detail = json.loads(log.detail)
    if hang:
        assert elapsed < 60  # Far below the child's 120 s sleep, so the budget ended it.
        assert children[0].returncode != 0
        assert detail["result"] == "saved password check incomplete" and detail["tried"] is None
    else:
        assert children[0].returncode == 0
        assert detail["result"] == "no saved password fits" and detail["tried"] == 25
    assert result["error_code"] == ENCRYPTED_PDF_ERROR_CODE
    original = Path(_file(db_session, result).original_file_path)
    assert list(original.parent.iterdir()) == [original]
    assert received == hash_file(original)
    downstream.assert_not_called()
    # A failed child does not poison the next document.
    _save(db_session, "bob", "Other user")
    another = tmp_path / "other.pdf"
    _protected(another)
    process_document.run(str(another), owner_id="bob")
    downstream.assert_called_once()


def test_index_only_retains_protected_input(tmp_path: Path, db_session: Session, downstream: Mock) -> None:
    source = tmp_path / "index.pdf"
    _protected(source)
    record = _file(db_session, process_document.run(str(source), owner_id="alice"))
    original = Path(record.original_file_path)
    _save(db_session, "alice", "Archive")
    result = process_document.run(str(original), file_id=record.id, index_only=True)
    assert result["status"] == "Index-first pending OCR"
    assert original.is_file() and Path(_file(db_session, result).original_file_path).is_file()
    downstream.assert_not_called()


@pytest.mark.slow
def test_forty_mb_within_budget(tmp_path: Path, db_session: Session, downstream: Mock) -> None:
    source = tmp_path / "large.pdf"
    _protected(source, mb=40)
    assert source.stat().st_size >= 40 * 1024 * 1024
    _save(db_session, "alice", "Large")
    started = time.monotonic()
    result = process_document.run(str(source), owner_id="alice")
    assert time.monotonic() - started < settings.pdf_password_auto_budget_seconds
    downstream.assert_called_once()
    assert _file(db_session, result).original_file_path.endswith(".unlocked.pdf")
