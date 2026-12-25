"""Guessing an unknown PDF password with UPPPDF: the isolated worker, the bounded
parent runner, and the owner-only, off-by-default API action."""

import os
import sys
import time
import types
from pathlib import Path
from unittest.mock import Mock, patch

import pikepdf
import pytest
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord
from app.tasks.process_document import process_document
from app.utils import pdf_guess_worker as worker
from app.utils.file_operations import hash_file
from app.utils.pdf_security import ENCRYPTED_PDF_MESSAGE
from app.utils.pdf_unlock import PdfNotEncryptedError, guess_for_request
from app.utils.tribe_scope import ensure_document_scope

SECRET = "secret"  # Test PDFs only.


def _pdf(path: Path, password: str | None = SECRET) -> None:
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        encryption = pikepdf.Encryption(owner="o", user=password) if password else False
        pdf.save(path, encryption=encryption)


def _fake_upppdf(password: str | None) -> types.ModuleType:
    """A stand-in for the real package: decrypt with `password`, else report failure."""

    class FakeUnlocker:
        pdfcrack_available = True

        def __init__(self, input_dir: str, output_dir: str) -> None:
            pass

        def unlock_with_known_passwords(self, pdf_path: Path, output_path: Path):
            if password is None:
                return False, None
            with pikepdf.open(pdf_path, password=password) as pdf:
                pdf.save(output_path)
            return True, password

        def unlock_with_pdfcrack(self, pdf_path: Path, output_path: Path):
            return False, None

    module = types.ModuleType("upppdf")
    module.PDFUnlocker = FakeUnlocker
    return module


@pytest.fixture
def fake_upppdf(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    password = getattr(request, "param", SECRET)
    monkeypatch.setitem(sys.modules, "upppdf", _fake_upppdf(password))


def test_worker_rejects_unencrypted(tmp_path: Path, fake_upppdf: None) -> None:
    source, target = tmp_path / "plain.pdf", tmp_path / "out.pdf"
    _pdf(source, password=None)
    origin = os.getcwd()
    assert worker._guess(str(source), str(target), False) == worker.EXIT_NOT_ENCRYPTED
    assert not target.exists()
    assert os.getcwd() == origin  # The worker restores its working directory.


def test_worker_unlocks_with_common_password(tmp_path: Path, fake_upppdf: None) -> None:
    source, target = tmp_path / "locked.pdf", tmp_path / "out.pdf"
    _pdf(source)
    assert worker._guess(str(source), str(target), False) == worker.EXIT_OK
    with pikepdf.open(target) as pdf:
        assert not pdf.is_encrypted and len(pdf.pages) == 1


@pytest.mark.parametrize("fake_upppdf", [None], indirect=True)
def test_worker_no_match(tmp_path: Path, fake_upppdf: None) -> None:
    source, target = tmp_path / "locked.pdf", tmp_path / "out.pdf"
    _pdf(source)
    assert worker._guess(str(source), str(target), False) == worker.EXIT_NO_MATCH
    assert not target.exists()


def _run_with_stub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> Path:
    stub = tmp_path / "stub_worker.py"
    stub.write_text(body)
    monkeypatch.setattr("app.utils.pdf_unlock._GUESS_CHECKER", stub)
    return stub


def test_guess_for_request_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The child receives its paths through the environment and writes the target.
    _run_with_stub(
        monkeypatch,
        tmp_path,
        "import json, os, sys\n"
        "p = json.loads(os.environ['PDF_GUESS_PAYLOAD'])\n"
        "open(p[1], 'wb').write(b'%PDF-1.4 unlocked')\n"
        "sys.exit(0)\n",
    )
    source, staged = tmp_path / "s.pdf", tmp_path / "staged.pdf"
    source.write_bytes(b"x")
    assert guess_for_request(source, staged, bruteforce=False, deadline=time.monotonic() + 30) is True
    assert staged.read_bytes() == b"%PDF-1.4 unlocked"


def test_guess_for_request_no_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_with_stub(monkeypatch, tmp_path, "import sys; sys.exit(4)\n")
    source, staged = tmp_path / "s.pdf", tmp_path / "staged.pdf"
    source.write_bytes(b"x")
    assert guess_for_request(source, staged, bruteforce=False, deadline=time.monotonic() + 30) is False


def test_guess_for_request_not_encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_with_stub(monkeypatch, tmp_path, "import sys; sys.exit(2)\n")
    source, staged = tmp_path / "s.pdf", tmp_path / "staged.pdf"
    source.write_bytes(b"x")
    with pytest.raises(PdfNotEncryptedError):
        guess_for_request(source, staged, bruteforce=False, deadline=time.monotonic() + 30)


def test_guess_for_request_kills_slow_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A child (and any grandchild) that ignores the budget is killed at the deadline.
    marker = tmp_path / "still_running"
    _run_with_stub(
        monkeypatch,
        tmp_path,
        f"import time\nopen({str(marker)!r}, 'w').close()\ntime.sleep(60)\n",
    )
    source, staged = tmp_path / "s.pdf", tmp_path / "staged.pdf"
    source.write_bytes(b"x")
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        guess_for_request(source, staged, bruteforce=False, deadline=time.monotonic() + 1)
    assert time.monotonic() - started < 10
    assert not staged.exists()


# --- API --------------------------------------------------------------------


def _record(db: Session, owner: str = "alice") -> FileRecord:
    source = Path(settings.workdir) / "original" / f"{owner}.pdf"
    _pdf(source)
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


@pytest.fixture
def locked(db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FileRecord:
    (tmp_path / "original").mkdir()
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr("app.api.files._get_auth_limiter", lambda: FixedWindowRateLimiter(MemoryStorage()))
    monkeypatch.setattr("app.api.files.invalidate_attention_counts", Mock())
    return _record(db_session)


def _url(record: FileRecord) -> str:
    return f"/api/files/{record.id}/unlock"


def test_guess_disabled_is_rejected(client: TestClient, locked: FileRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "pdf_password_guess_enabled", False)
    assert client.post(_url(locked), json={"guess": True}).status_code == 403


def test_guess_enabled_queues_on_success(
    client: TestClient, db_session: Session, locked: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "pdf_password_guess_enabled", True)

    def fake_guess(source: Path, staged: Path, *, bruteforce: bool, deadline: float) -> bool:
        _pdf(staged, password=None)  # A verified, unencrypted staging copy.
        return True

    monkeypatch.setattr("app.api.files.guess_for_request", fake_guess)
    with patch.object(process_document, "delay", return_value=Mock(id="guess-task")):
        result = client.post(_url(locked), json={"guess": True})
    assert result.status_code == 200
    assert result.json()["task_id"] == "guess-task"
    db_session.refresh(locked)
    assert locked.original_file_path.endswith(".unlocked.pdf")


def test_guess_no_match_returns_422(client: TestClient, locked: FileRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "pdf_password_guess_enabled", True)
    monkeypatch.setattr("app.api.files.guess_for_request", lambda *a, **k: False)
    assert client.post(_url(locked), json={"guess": True}).status_code == 422


def test_guess_not_offered_in_batch(client: TestClient, locked: FileRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "pdf_password_guess_enabled", True)
    result = client.post("/api/files/unlock-batch", json={"guess": True, "file_ids": [locked.id]})
    assert result.status_code == 422


def test_guess_is_owner_only(
    client: TestClient, db_session: Session, locked: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "pdf_password_guess_enabled", True)
    monkeypatch.setattr("app.api.files.guess_for_request", lambda *a, **k: True)
    other = _record(db_session, owner="bob")
    assert client.post(_url(other), json={"guess": True}).status_code == 404
