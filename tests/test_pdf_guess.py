"""Guessing an unknown PDF password with UPPPDF: the isolated worker, the bounded
parent runner, and the owner-only, off-by-default API action."""

import os
import time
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

SECRET = "secret"  # Test PDFs only. Not in UPPPDF's common-password list.
COMMON = "password"  # In UPPPDF's common-password list.


def _pdf(path: Path, password: str | None = SECRET) -> None:
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        encryption = pikepdf.Encryption(owner="o", user=password) if password else False
        pdf.save(path, encryption=encryption)


def test_worker_rejects_unencrypted(tmp_path: Path) -> None:
    source, target = tmp_path / "plain.pdf", tmp_path / "out.pdf"
    _pdf(source, password=None)
    origin = os.getcwd()
    assert worker._guess(str(source), str(target), False) == worker.EXIT_NOT_ENCRYPTED
    assert not target.exists()
    assert os.getcwd() == origin  # The worker restores its working directory.


def test_worker_unlocks_with_common_password(tmp_path: Path) -> None:
    # Exercises the real vendored UPPPDF against a weak, common password.
    source, target = tmp_path / "locked.pdf", tmp_path / "out.pdf"
    _pdf(source, password=COMMON)
    assert worker._guess(str(source), str(target), False) == worker.EXIT_OK
    with pikepdf.open(target) as pdf:
        assert not pdf.is_encrypted and len(pdf.pages) == 1


def test_worker_no_match(tmp_path: Path) -> None:
    source, target = tmp_path / "locked.pdf", tmp_path / "out.pdf"
    _pdf(source, password=SECRET)  # Not in the common-password list.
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


def test_cli_batch_owner_scope_dry_run_and_apply(
    tmp_path: Path, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pdf-guess-batch CLI: owner-only, dry run by default, one document at a time."""
    from click.testing import CliRunner
    from sqlalchemy.orm import sessionmaker

    from app.cli import cli
    from app.models import ProcessingLog
    from app.utils.pdf_security import ENCRYPTED_PDF_ERROR_CODE
    from app.utils.pdf_unlock import unlocked_target

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "pdf_password_guess_max_mb", 25)
    monkeypatch.setattr(settings, "pdf_password_guess_budget_seconds", 30.0)
    originals = tmp_path / "original"
    originals.mkdir()

    def locked(owner: str, file_id: int) -> FileRecord:
        source = originals / f"doc{file_id}.pdf"
        _pdf(source, password=COMMON)  # weak, in the common list
        record = FileRecord(
            id=file_id,
            owner_id=owner,
            filehash=f"h{file_id}",
            file_size=source.stat().st_size,
            local_filename=str(source),
            original_file_path=str(source),
        )
        db_session.add(record)
        db_session.add(
            ProcessingLog(file_id=file_id, step_name="check_text", status="failure", detail=ENCRYPTED_PDF_ERROR_CODE)
        )
        return record

    locked("alice", 1)
    locked("bob", 2)  # another account's locked PDF must never be touched
    db_session.commit()

    target = unlocked_target(originals / "doc1.pdf")
    factory = sessionmaker(bind=db_session.get_bind())

    def publish(db: Session, record: FileRecord, staged: Path, dest: Path, **_kw: object) -> str:
        os.replace(staged, dest)  # stand in for the full swap/continue-processing machinery
        return "ok"

    args = ["--token", "synthetic", "pdf-guess-batch", "--owner", "alice"]
    runner = CliRunner()
    with (
        patch("app.database.SessionLocal", factory),
        patch("app.utils.user_scope.get_current_owner_id", return_value="alice"),
        patch("app.api.queue.read_queue_depths", return_value={"queues": {"document_processor": 0}}),
        patch("app.utils.pdf_unlock.publish_staged_unlock", side_effect=publish) as published,
    ):
        dry = runner.invoke(cli, args)
        assert dry.exit_code == 0, dry.output
        assert "\n1\n" in "\n" + dry.output and "\n2\n" not in "\n" + dry.output  # only alice's id, listed once
        assert not target.exists() and published.call_count == 0  # dry run changes nothing

        wrong = runner.invoke(cli, ["--token", "synthetic", "pdf-guess-batch", "--owner", "bob"])
        assert wrong.exit_code != 0 and "must belong" in wrong.output

        applied = runner.invoke(cli, args + ["--apply"])
        assert applied.exit_code == 0, applied.output
        assert published.call_count == 1
        assert '"unlocked": 1' in applied.output and '"dry_run": false' in applied.output
        with pikepdf.open(target) as pdf:
            assert not pdf.is_encrypted  # the published copy is genuinely unlocked


def _locked(db: Session, originals: Path, owner: str, file_id: int) -> None:
    from app.models import ProcessingLog
    from app.utils.pdf_security import ENCRYPTED_PDF_ERROR_CODE

    source = originals / f"doc{file_id}.pdf"
    _pdf(source, password=COMMON)
    db.add(
        FileRecord(
            id=file_id,
            owner_id=owner,
            filehash=f"h{file_id}",
            file_size=source.stat().st_size,
            local_filename=str(source),
            original_file_path=str(source),
        )
    )
    db.add(ProcessingLog(file_id=file_id, step_name="check_text", status="failure", detail=ENCRYPTED_PDF_ERROR_CODE))


def test_cli_batch_branches(tmp_path: Path, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """No-match, timeout, busy-wait, size/limit and publish-failure branches of pdf-guess-batch."""
    import json

    from click.testing import CliRunner
    from sqlalchemy.orm import sessionmaker

    from app.cli import cli
    from app.utils.pdf_unlock import unlocked_target

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "pdf_password_guess_max_mb", 25)
    monkeypatch.setattr(settings, "pdf_password_guess_budget_seconds", 30.0)
    originals = tmp_path / "original"
    originals.mkdir()
    for fid in (1, 2, 3):
        _locked(db_session, originals, "alice", fid)
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    args = ["--token", "synthetic", "pdf-guess-batch", "--owner", "alice", "--apply"]

    def run(invoke_args: list[str], guess: object, depths: object, publish: object) -> dict:
        runner = CliRunner()
        with (
            patch("app.database.SessionLocal", factory),
            patch("app.utils.user_scope.get_current_owner_id", return_value="alice"),
            patch("app.api.queue.read_queue_depths", side_effect=depths),
            patch("app.utils.pdf_unlock.guess_for_request", side_effect=guess),
            patch("app.utils.pdf_unlock.publish_staged_unlock", side_effect=publish),
            patch("time.sleep"),
        ):
            result = runner.invoke(cli, invoke_args)
        assert result.exit_code == 0, result.output
        return json.loads(result.output[result.output.index("{") :])  # skip the echoed file IDs

    free = {"queues": {"document_processor": 0}}

    def wrote(db: object, record: object, staged: Path, dest: Path, **_kw: object) -> str:
        dest.write_bytes(b"%PDF-1.4\n%%EOF\n")
        return "ok"

    # id1 no-match, id2 times out, id3 unlocks -> checked 3, unlocked 1, timed_out 1.
    summary = run(args, guess=[False, TimeoutError(), True], depths=lambda *_a, **_k: free, publish=wrote)
    assert summary["checked"] == 3 and summary["unlocked"] == 1 and summary["timed_out"] == 1

    # A busy queue is waited out before the one remaining candidate is tried.
    target3 = unlocked_target(originals / "doc3.pdf")
    assert target3.exists()  # unlocked above
    busy = iter([{"queues": {"document_processor": 99}}, free])
    summary = run(
        ["--token", "synthetic", "pdf-guess-batch", "--owner", "alice", "--apply", "--limit", "1"],
        guess=[False],
        depths=lambda *_a, **_k: next(busy),
        publish=wrote,
    )
    assert summary["checked"] == 1  # --limit stops after one candidate

    # Publish failure leaves the document locked and is counted as skipped, not unlocked.
    (originals / "doc3.pdf").unlink()
    target3.unlink()
    summary = run(
        ["--token", "synthetic", "pdf-guess-batch", "--owner", "alice", "--apply"],
        guess=[PdfNotEncryptedError(), True],
        depths=lambda *_a, **_k: free,
        publish=Exception("boom"),
    )
    assert summary["unlocked"] == 0 and summary["skipped"] >= 1

    # An already-unlocked candidate is skipped before any guess; a parser error is swallowed.
    _locked(db_session, originals, "alice", 4)
    _locked(db_session, originals, "alice", 5)
    db_session.commit()
    unlocked_target(originals / "doc4.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")  # already done
    summary = run(args, guess=[ValueError("bad pdf")], depths=lambda *_a, **_k: free, publish=wrote)
    assert summary["unlocked"] == 0 and summary["skipped"] >= 2  # doc4 (target exists) + doc5 (guess error)


def test_owner_scope_request_runs_the_token_scope_check() -> None:
    """A bare request scope made get_current_owner_id raise for a Bearer token (multi-user)."""
    from app.cli import _owner_scope_request
    from app.utils.token_scopes import check_request

    req = _owner_scope_request("de_example")
    assert req.method == "GET" and req.url.path == "/"  # complete scope, no KeyError
    check_request(["*"], req)  # must not raise
