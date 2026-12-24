"""Deleted documents go to a trash and can be restored (#1706)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AuditLog, FileRecord, TribeMembership
from app.utils import trash

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, int]:
    """Alice and Bob share a Tribe; each owns one non-private document."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "allow_file_delete", True)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.utils.meilisearch_client.delete_document", lambda file_id: True)
    monkeypatch.setattr("app.utils.page_completeness._add_to_search", lambda record: None)
    ids = {}
    for user in ("alice", "bob"):
        db_session.add(TribeMembership(user_id=user, tenant_id="t", tribe_id="family"))
        record = FileRecord(
            owner_id=user,
            tenant_id="t",
            tribe_id="family",
            filehash=f"hash-{user}",
            file_size=10,
            original_filename=f"{user}.pdf",
            local_filename=f"{user}.pdf",
            ai_metadata='{"title": "Letter for ' + user + '"}',
        )
        db_session.add(record)
        db_session.flush()
        ids[user] = record.id
    db_session.commit()
    return ids


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def test_delete_moves_to_trash_and_hides_everywhere(client: TestClient, db_session: Session, tribe, monkeypatch):
    _as(monkeypatch, "alice")
    assert client.delete(f"/api/files/{tribe['alice']}").json()["trashed_ids"] == [tribe["alice"]]

    db_session.expire_all()
    assert db_session.query(FileRecord).filter_by(id=tribe["alice"]).first() is None
    assert db_session.query(func.count(FileRecord.id)).scalar() == 1
    assert db_session.get(FileRecord, tribe["alice"]) is None
    assert client.get(f"/api/files/{tribe['alice']}").status_code == 404
    listed = client.get("/api/files").json()
    assert tribe["alice"] not in [item["id"] for item in listed.get("files", listed.get("items", []))]

    kept = trash.with_trashed(db_session.query(FileRecord)).filter_by(id=tribe["alice"]).one()
    assert kept.deleted_by == "alice" and kept.deleted_at is not None

    items = client.get("/api/trash").json()["items"]
    assert [(i["id"], i["title"]) for i in items] == [(tribe["alice"], "Letter for alice")]


def test_restore_brings_the_document_back(client: TestClient, db_session: Session, tribe, monkeypatch):
    _as(monkeypatch, "alice")
    client.post("/api/files/bulk-delete", json=[tribe["alice"]])
    response = client.post("/api/trash/restore", json={"file_ids": [tribe["alice"]]})
    assert response.status_code == 200 and response.json()["restored_ids"] == [tribe["alice"]]
    db_session.expire_all()
    record = db_session.query(FileRecord).filter_by(id=tribe["alice"]).one()
    assert record.deleted_at is None and record.ai_metadata == '{"title": "Letter for alice"}'
    assert client.get("/api/trash").json()["items"] == []


def test_other_tribe_member_cannot_see_restore_or_delete_my_trash(
    client: TestClient, db_session: Session, tribe, monkeypatch
):
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{tribe['alice']}")
    _as(monkeypatch, "bob")
    assert client.get("/api/trash").json()["items"] == []
    assert client.post("/api/trash/restore", json={"file_ids": [tribe["alice"]]}).status_code == 404
    assert client.post("/api/trash/delete", json={"file_ids": [tribe["alice"]]}).status_code == 404
    db_session.expire_all()
    assert trash.with_trashed(db_session.query(FileRecord)).filter_by(id=tribe["alice"]).one().deleted_at


def test_member_cannot_trash_someone_elses_document(client: TestClient, tribe, monkeypatch):
    _as(monkeypatch, "bob")
    assert client.delete(f"/api/files/{tribe['alice']}").status_code == 403


def test_delete_now_removes_the_row(client: TestClient, db_session: Session, tribe, monkeypatch):
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{tribe['alice']}")
    assert client.post("/api/trash/delete", json={"file_ids": [tribe["alice"]]}).status_code == 200
    db_session.expire_all()
    assert trash.with_trashed(db_session.query(FileRecord)).filter_by(id=tribe["alice"]).first() is None
    entries = db_session.query(AuditLog).order_by(AuditLog.id).all()
    assert [(e.user, e.action) for e in entries] == [("alice", "document.trash"), ("alice", "document.delete")]
    assert all(json.loads(e.details)["tribe_ids"] == ["family"] for e in entries)
    assert all("alice.pdf" not in (e.details or "") for e in entries)


def test_legal_hold_still_blocks_delete(client: TestClient, db_session: Session, tribe, monkeypatch):
    _as(monkeypatch, "alice")
    record = db_session.get(FileRecord, tribe["alice"])
    record.legal_hold = True
    db_session.commit()
    assert client.delete(f"/api/files/{tribe['alice']}").status_code == 409


def test_purge_removes_only_expired_documents(db_session: Session, tribe, monkeypatch):
    monkeypatch.setattr(settings, "trash_retention_days", 30)
    now = datetime(2027, 3, 1, tzinfo=timezone.utc)
    old, recent = (db_session.get(FileRecord, tribe[u]) for u in ("alice", "bob"))
    old.deleted_at = now - timedelta(days=31)
    recent.deleted_at = now - timedelta(days=29)
    db_session.commit()

    assert trash.purge_expired(db_session, now=now) == 1
    remaining = trash.with_trashed(db_session.query(FileRecord.id)).all()
    assert [r.id for r in remaining] == [tribe["bob"]]
    assert trash.purge_expired(db_session, now=now) == 0  # idempotent


def _with_files(db_session: Session, file_id: int, root: Path) -> dict[str, Path]:
    """Give a document an original, a processed copy with its metadata file, and a working copy."""
    paths = {
        "original": root / "original" / f"{file_id}.pdf",
        "processed": root / "processed" / f"{file_id}.pdf",
        "metadata": root / "processed" / f"{file_id}.json",
        "working": root / "tmp" / f"{file_id}.pdf",
    }
    for path in paths.values():
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"content")
    record = trash.with_trashed(db_session.query(FileRecord)).filter_by(id=file_id).one()
    record.original_file_path = str(paths["original"])
    record.processed_file_path = str(paths["processed"])
    record.local_filename = str(paths["working"])
    db_session.commit()
    return paths


def test_delete_now_removes_the_files_but_the_trash_keeps_them(
    client: TestClient, db_session: Session, tribe, monkeypatch, tmp_path: Path
):
    """#1972: until the final delete a restore needs the files, afterwards none may be left."""
    _as(monkeypatch, "alice")
    paths = _with_files(db_session, tribe["alice"], tmp_path)
    others = _with_files(db_session, tribe["bob"], tmp_path)
    client.delete(f"/api/files/{tribe['alice']}")
    assert all(path.exists() for path in paths.values())
    assert client.post("/api/trash/delete", json={"file_ids": [tribe["alice"]]}).status_code == 200
    assert not any(path.exists() for path in paths.values())
    assert all(path.exists() for path in others.values())


def _expire(db_session: Session, *file_ids: int) -> None:
    for file_id in file_ids:
        db_session.get(FileRecord, file_id).deleted_at = datetime.now(timezone.utc) - timedelta(days=31)
    db_session.commit()


def test_a_file_that_another_document_uses_stays_until_the_last_one_goes(db_session: Session, tribe, tmp_path: Path):
    paths = _with_files(db_session, tribe["alice"], tmp_path)
    db_session.get(FileRecord, tribe["bob"]).original_file_path = f"original/{tribe['alice']}.pdf"  # another spelling
    db_session.commit()
    _expire(db_session, tribe["alice"])
    assert trash.purge_expired(db_session) == 1
    assert paths["original"].exists() and not paths["processed"].exists()
    _expire(db_session, tribe["bob"])
    assert trash.purge_expired(db_session) == 1
    assert not paths["original"].exists()


def test_two_expired_documents_with_one_file_leave_nothing(db_session: Session, tribe, tmp_path: Path):
    paths = _with_files(db_session, tribe["alice"], tmp_path)
    db_session.get(FileRecord, tribe["bob"]).original_file_path = str(paths["original"])
    db_session.commit()
    _expire(db_session, tribe["alice"], tribe["bob"])
    assert trash.purge_expired(db_session) == 2
    assert not paths["original"].exists()


def test_purge_never_touches_paths_outside_the_working_folder_or_links(
    db_session: Session, tribe, monkeypatch, tmp_path: Path
):
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setattr(settings, "workdir", str(workdir))
    outside = tmp_path / "outside.pdf"
    inside = workdir / "kept.pdf"
    for path in (outside, inside):
        path.write_bytes(b"content")
    (workdir / "link.pdf").symlink_to(inside)
    record = db_session.get(FileRecord, tribe["alice"])
    record.original_file_path = str(outside)
    record.processed_file_path = str(workdir / ".." / "outside.pdf")
    record.local_filename = str(workdir / "link.pdf")
    _expire(db_session, tribe["alice"])
    assert trash.purge_expired(db_session) == 1
    assert outside.exists() and inside.exists()


def test_a_document_whose_file_cannot_be_removed_stays_in_the_trash(
    client: TestClient, db_session: Session, tribe, monkeypatch, tmp_path: Path
):
    stuck = _with_files(db_session, tribe["alice"], tmp_path)["original"]
    unlink = Path.unlink

    def refuse(self: Path, missing_ok: bool = False) -> None:
        if self == stuck:
            raise PermissionError
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)
    _expire(db_session, tribe["alice"], tribe["bob"])
    assert trash.purge_expired(db_session) == 1  # bob's; the run ends although alice's fails
    _as(monkeypatch, "alice")
    assert client.post("/api/trash/delete", json={"file_ids": [tribe["alice"]]}).status_code == 500
    db_session.expire_all()
    assert trash.trashed_only(db_session.query(FileRecord)).one().id == tribe["alice"]

    monkeypatch.setattr(Path, "unlink", unlink)
    assert trash.purge_expired(db_session) == 1
    assert not stuck.exists()


def test_purge_keeps_documents_on_legal_hold(db_session: Session, tribe, monkeypatch):
    record = db_session.get(FileRecord, tribe["alice"])
    record.deleted_at = datetime.now(timezone.utc) - timedelta(days=400)
    record.legal_hold = True
    db_session.commit()
    assert trash.purge_expired(db_session) == 0


def test_trash_page_renders(client: TestClient, tribe, monkeypatch):
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{tribe['alice']}")
    response = client.get("/trash")
    assert response.status_code == 200
    assert "trash-app" in response.text
