"""Tests for GET /api/admin/overview."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.models import (
    AuditLog,
    BackupRecord,
    CredentialCheckState,
    DocumentSplitProposal,
    FileProcessingStep,
    FileRecord,
    UserProfile,
)

_ADMIN = {"email": "admin@example.com", "is_admin": True}
_NO_WORKERS = {"active": [], "reserved": [], "scheduled": [], "workers_online": 0}


def _get(client):
    with (
        patch("app.auth.get_current_user", return_value=_ADMIN),
        patch("app.api.queue._get_celery_inspect_stats", return_value={**_NO_WORKERS, "workers_online": 2}),
        patch("redis.Redis") as mock_redis,
    ):
        mock_redis.from_url.return_value.llen.return_value = 3
        return client.get("/api/admin/overview")


@pytest.mark.unit
def test_overview_requires_admin(client):
    assert client.get("/api/admin/overview").status_code == 403
    with patch("app.auth.get_current_user", return_value={"email": "user@example.com", "is_admin": False}):
        assert client.get("/api/admin/overview").status_code == 403


@pytest.mark.unit
def test_overview_on_empty_database(client):
    response = _get(client)
    assert response.status_code == 200
    data = response.json()
    assert data["unavailable"] == []
    assert data["health"]["workers_online"] == 2
    assert data["health"]["queued_tasks"] > 0
    assert data["health"]["last_backup_at"] is None
    assert set(data["attention"].values()) == {0}
    assert len(data["throughput"]) == 14
    assert sum(day["received"] for day in data["throughput"]) == 0
    assert data["accounts"]["total"] == 0
    assert data["recent_actions"] == []


@pytest.mark.unit
def test_overview_reports_data(client, db_session):
    now = datetime.now(timezone.utc)
    files = [
        FileRecord(filehash=f"h{i}", local_filename=f"/tmp/f{i}.pdf", file_size=1, owner_id="alice" if i < 3 else "bob")
        for i in range(4)
    ]
    old = FileRecord(
        filehash="old", local_filename="/tmp/old.pdf", file_size=1, owner_id="bob", created_at=now - timedelta(days=60)
    )
    db_session.add_all([*files, old])
    db_session.commit()
    db_session.add_all(
        [
            FileProcessingStep(file_id=files[0].id, step_name="process_document", status="failure"),
            DocumentSplitProposal(file_id=files[1].id, status="needs_review", detector_version=1),
            CredentialCheckState(service_name="dropbox", failure_count=2, recovered=False),
            CredentialCheckState(service_name="onedrive", failure_count=3, recovered=True),
            BackupRecord(filename="b1.tar.gz", backup_type="daily", status="ok"),
            BackupRecord(filename="b2.tar.gz", backup_type="daily", status="failed"),
            UserProfile(user_id="alice"),
            UserProfile(user_id="bob", is_blocked=True),
            AuditLog(user="admin", action="settings.update", details='{"secret": "do-not-return"}'),
        ]
    )
    db_session.commit()

    data = _get(client).json()

    assert data["unavailable"] == []
    assert data["attention"]["splits_to_review"] == 1
    assert data["attention"]["failing_credentials"] == 1
    assert data["health"]["last_backup_at"] is not None
    assert sum(day["received"] for day in data["throughput"]) == 4
    assert sum(day["failed"] for day in data["throughput"]) == 1
    assert data["throughput"][-1]["date"] == now.date().isoformat()
    assert data["accounts"]["total"] == 2
    assert data["accounts"]["blocked"] == 1
    assert data["accounts"]["documents_total"] == 5
    assert data["accounts"]["most_active"][0] == {"user_id": "alice", "documents_last_30_days": 3}
    assert data["recent_actions"][0]["action"] == "settings.update"
    assert "details" not in data["recent_actions"][0]
    assert "do-not-return" not in _get(client).text


@pytest.mark.unit
def test_overview_keeps_other_sections_when_one_fails(client):
    with patch("app.api.admin_overview._accounts", side_effect=RuntimeError("boom")):
        data = _get(client).json()
    assert data["accounts"] is None
    assert data["unavailable"] == ["accounts"]
    assert data["health"] is not None
    assert len(data["throughput"]) == 14


@pytest.mark.unit
@pytest.mark.parametrize("unreadable", [False, True])
def test_overview_counts_pdf_tools_including_backlog_lanes(client: TestClient, unreadable: bool) -> None:
    """A missing priority lane makes the PDF count unknown, never an empty queue."""

    def length(name: str) -> int:
        if unreadable and name == "pdf_tools\x06\x169":
            raise TimeoutError
        return {"pdf_tools": 3, "pdf_tools\x06\x169": 5, "default": 1}.get(name, 0)

    with (
        patch("app.auth.get_current_user", return_value=_ADMIN),
        patch("app.api.queue._get_celery_inspect_stats", return_value=_NO_WORKERS),
        patch("redis.Redis") as mock_redis,
    ):
        mock_redis.from_url.return_value.llen.side_effect = length
        health = client.get("/api/admin/overview").json()["health"]
    assert health["pdf_tools_queued"] == (None if unreadable else 8)
    assert health["queued_tasks"] == (4 if unreadable else 9)


@pytest.mark.unit
def test_overview_reports_unreachable_queue_as_unknown(client):
    with (
        patch("app.auth.get_current_user", return_value=_ADMIN),
        patch("app.api.queue._get_celery_inspect_stats", return_value=_NO_WORKERS),
        patch("redis.Redis") as mock_redis,
    ):
        mock_redis.from_url.side_effect = ConnectionError("down")
        data = client.get("/api/admin/overview").json()
    assert data["health"]["queued_tasks"] is None
    assert data["health"]["queue_state"] == "unreachable"
    assert data["health"]["workers_online"] == 0


@pytest.mark.unit
def test_overview_tells_unreachable_from_empty_when_reads_fail(client):
    """A lazy Redis client that fails on every read must not look like an empty queue."""
    with (
        patch("app.auth.get_current_user", return_value=_ADMIN),
        patch("app.api.queue._get_celery_inspect_stats", return_value=_NO_WORKERS),
        patch("redis.Redis") as mock_redis,
    ):
        mock_redis.from_url.return_value.llen.side_effect = ConnectionError("down")
        data = client.get("/api/admin/overview").json()
    assert data["health"]["queued_tasks"] is None
    assert data["health"]["queue_state"] == "unreachable"


@pytest.mark.unit
def test_overview_warns_about_destination_addresses(client):
    with patch("app.services.mail_copies.crowded_destinations", return_value=151):
        assert _get(client).json()["attention"]["mail_copy_destinations"] == 151
