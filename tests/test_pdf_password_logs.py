"""Saved PDF password labels and attempts belong only to the document owner's account."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, FileShare, ProcessingLog, TribeMembership
from app.services.account_deletion import CONFIRMATION, delete_account
from app.utils.migrate_logs_to_steps import _parse_logs_to_step_states

pytestmark = pytest.mark.integration
TASK = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PRIVATE_TASK = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PRIVATE_MARKERS = ("pdf_password_match", "pdf_password_miss", "Synthetic bank", "No saved match", "attempt details")


@pytest.fixture
def document(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> FileRecord:
    """Provide an ordinary log followed by the two kinds of private event."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    record = FileRecord(
        owner_id="alice",
        tenant_id="test",
        tribe_id="team",
        filehash="synthetic",
        file_size=20,
        original_filename="letter.pdf",
        local_filename="test.pdf",
    )
    db_session.add(record)
    db_session.flush()
    for user in ("alice", "admin", "peer", "viewer", "editor"):
        shared = user in ("viewer", "editor")
        db_session.add(TribeMembership(user_id=user, tenant_id="test", tribe_id="other" if shared else "team"))
        if shared:
            db_session.add(FileShare(file_id=record.id, owner_id="alice", shared_with_user_id=user, role=user))
    start = datetime(2026, 12, 16, tzinfo=timezone.utc)
    for index, (step, message, task) in enumerate(
        (
            ("check_text", "Ordinary processing", TASK),
            ("pdf_password_match", "Unlocked with Synthetic bank", TASK),
            ("pdf_password_miss", "No saved match", PRIVATE_TASK),
        )
    ):
        db_session.add(
            ProcessingLog(
                file_id=record.id,
                task_id=task,
                step_name=step,
                message=message,
                status="success" if index < 2 else "skipped",
                detail="attempt details" if index else None,
                timestamp=start + timedelta(seconds=index),
            )
        )
    db_session.commit()
    return record


@pytest.mark.parametrize("user", ["viewer", "editor", "peer", "admin"])
def test_shared_and_admin_access_hides_password_events(
    client: TestClient, document: FileRecord, user: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "is_admin": user == "admin"})
    for path in (
        "/api/logs",
        f"/api/logs?file_id={document.id}&limit=1",
        f"/api/logs/file/{document.id}",
        f"/api/logs/task/{TASK}",
        f"/api/files/{document.id}",
        f"/files/{document.id}/process",
    ):
        response = client.get(path)
        assert response.status_code == 200 and "Ordinary processing" in response.text, path
        assert all(marker not in response.text for marker in PRIVATE_MARKERS), path
        if path.startswith(("/api/logs/file/", "/api/logs/task/")):
            assert response.json()["total_logs"] == 1
        if path.endswith("/process"):
            assert len(response.context["logs"]) == 1
    assert client.get(f"/api/logs/task/{PRIVATE_TASK}").status_code == 404
    assert client.get(f"/api/logs?task_id={PRIVATE_TASK}").json() == []


def test_owner_keeps_history(client: TestClient, document: FileRecord, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    for path in (
        "/api/logs",
        f"/api/logs/file/{document.id}",
        f"/api/files/{document.id}",
        f"/files/{document.id}/process",
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert "Synthetic bank" in response.text and "No saved match" in response.text
    assert client.get(f"/api/logs/task/{TASK}").json()["total_logs"] == 2
    assert client.get(f"/api/logs/task/{PRIVATE_TASK}").json()["total_logs"] == 1


def test_single_account_and_ordinary_system_logs(
    client: TestClient, db_session: Session, document: FileRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    document.owner_id = None
    db_session.add(ProcessingLog(status="success", message="System event"))
    db_session.add(ProcessingLog(status="success", step_name="pdf_password_match", message="Detached label"))
    db_session.commit()
    data = client.get("/api/logs").text
    assert "System event" in data and "Synthetic bank" in data and "Detached label" not in data


def test_log_backfill_does_not_make_password_events_public_steps(db_session: Session, document: FileRecord) -> None:
    logs = db_session.query(ProcessingLog).filter_by(file_id=document.id).all()
    assert set(_parse_logs_to_step_states(logs)) == {"check_text"}


@pytest.fixture
def other_file_id(db_session: Session) -> int:
    record = FileRecord(
        owner_id="peer",
        tenant_id="test",
        tribe_id="team",
        filehash="other",
        file_size=20,
        original_filename="other.pdf",
        local_filename="other.pdf",
    )
    db_session.add(record)
    db_session.flush()
    db_session.add(ProcessingLog(file_id=record.id, step_name="pdf_password_match", status="success", message="Peer"))
    db_session.commit()
    return record.id


@pytest.mark.parametrize("bulk", [False, True])
def test_delete_removes_password_events_instead_of_detaching_them(
    client: TestClient,
    db_session: Session,
    document: FileRecord,
    other_file_id: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bulk: bool,
) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "allow_file_delete", True)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    if bulk:
        response = client.post("/api/files/bulk-delete", json=[document.id])
    else:
        response = client.delete(f"/api/files/{document.id}")
    assert response.status_code == 200
    # Password events stay while the document can be restored and go with the final delete (#1706)
    response = client.post("/api/trash/delete", json={"file_ids": [document.id]})
    assert response.status_code == 200
    assert set(db_session.query(ProcessingLog.file_id, ProcessingLog.message)) == {
        (None, "Ordinary processing"),
        (other_file_id, "Peer"),
    }


@pytest.mark.parametrize("action", ["claim", "bulk-claim", "assign-owner"])
def test_new_owner_does_not_inherit_single_user_password_events(
    client: TestClient,
    db_session: Session,
    document: FileRecord,
    other_file_id: int,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    document.owner_id = None
    db_session.query(TribeMembership).filter_by(user_id="admin").one().role = "admin"
    db_session.commit()
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "admin"})
    if action == "claim":
        response = client.post(f"/api/files/{document.id}/claim")
    elif action == "bulk-claim":
        response = client.post("/api/files/bulk-claim", json=[document.id, other_file_id])
    else:
        response = client.post(f"/api/files/assign-owner?owner_id=alice&file_ids={document.id}")
    assert response.status_code == 200
    assert document.owner_id == ("alice" if action == "assign-owner" else "admin")
    assert set(db_session.query(ProcessingLog.file_id, ProcessingLog.message)) == {
        (document.id, "Ordinary processing"),
        (other_file_id, "Peer"),
    }


@pytest.mark.parametrize("multi", [False, True])
def test_only_single_account_deletion_clears_unowned_password_events(
    db_session: Session,
    document: FileRecord,
    other_file_id: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    multi: bool,
) -> None:
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", multi)
    document.owner_id = None
    db_session.commit()
    with patch("app.services.account_deletion._delete_external_indexes"):
        result = delete_account(db_session, "alice", confirmation=CONFIRMATION, workdir=tmp_path)
    assert result["status"] == "deleted"
    assert db_session.query(ProcessingLog).filter_by(file_id=other_file_id).one().message == "Peer"
    remaining = db_session.query(ProcessingLog).filter_by(file_id=document.id).all()
    expected = {"check_text", "pdf_password_match", "pdf_password_miss"} if multi else {"check_text"}
    assert {row.step_name for row in remaining} == expected
