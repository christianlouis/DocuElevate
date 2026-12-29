"""Deleting a document can delete its copies at the storages too, and restoring brings them back."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import database
from app.config import settings
from app.models import FileProcessingStep, FileRecord, InAppNotification, TrashedCopy, TribeMembership, UserIntegration
from app.tasks import trashed_copies as task_module
from app.tasks.trash_purge import purge_trash
from app.utils import trash, trashed_copies, user_notification
from app.utils.copy_removal import KEPT_CHANGED, CopyKept, Place

pytestmark = pytest.mark.integration


class Shelf(Place):
    """A storage that only exists in memory: file names on it, and what it was asked."""

    files: set[str] = set()
    asked: list[str] = []
    problem: Exception | None = None
    has_trash = True

    def look(self, copy):
        self.asked.append(f"look {copy.name}")
        if self.problem:
            raise self.problem
        return {"name": copy.name} if copy.name in self.files else None

    def take(self, item):
        self.files.discard(item["name"])
        return item | {"way_back": True}

    def put(self, item):
        if self.has_trash:
            self.files.add(item["name"])
        return self.has_trash


@pytest.fixture
def world(client, db_session, monkeypatch, tmp_path):
    """Alice and Bob share a Tribe, Zoe is in another one. Nothing here reaches a real storage or queue."""
    for name, value in (("multi_user_enabled", True), ("allow_file_delete", True), ("vector_index_enabled", False)):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.utils.meilisearch_client.delete_document", lambda file_id: True)
    monkeypatch.setattr("app.utils.page_completeness._add_to_search", lambda record: None)
    for module in (trashed_copies, task_module, user_notification):
        monkeypatch.setattr(module, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(Shelf, "files", {"alice.pdf", "bob.pdf", "zoe.pdf"})
    monkeypatch.setattr(Shelf, "asked", [])
    monkeypatch.setattr(trashed_copies, "PLACES", {"DROPBOX": Shelf, "S3": Shelf})
    queued, sent = [], []
    monkeypatch.setattr(
        task_module.settle_trashed_copies, "apply_async", lambda args, countdown=0: queued.append((args[0], countdown))
    )
    monkeypatch.setattr(
        "app.tasks.upload_to_user_integration.upload_to_user_integration.delay", lambda *args: sent.append(args)
    )
    ids = {"queued": queued, "sent": sent}
    for user, tribe in (("alice", "family"), ("bob", "family"), ("zoe", "other")):
        db_session.add(TribeMembership(user_id=user, tenant_id="t", tribe_id=tribe))
        ids[user] = _document(db_session, user, tribe)
        ids[f"{user}-box"] = _place(db_session, user, "DROPBOX", f"Box of {user}")
        _delivered(db_session, ids[user], ids[f"{user}-box"])
    db_session.commit()
    return ids


def _document(db, user, tribe="family", name=None, **fields) -> int:
    name = name or f"{user}.pdf"
    record = FileRecord(
        owner_id=user,
        tenant_id="t",
        tribe_id=tribe,
        filehash=f"hash-{name}",
        file_size=10,
        original_filename=name,
        local_filename=name,
        processed_file_path=f"processed/{name}",
        **fields,
    )
    db.add(record)
    db.flush()
    return int(record.id)


def _place(db, user, kind, name, **fields) -> int:
    row = UserIntegration(
        owner_id=user, direction="DESTINATION", integration_type=kind, name=name, config="{}", **fields
    )
    db.add(row)
    db.flush()
    return int(row.id)


def _delivered(db, file_id, place_id, status="success") -> None:
    step = place_id if isinstance(place_id, str) else f"user_integration_{place_id}"
    db.add(FileProcessingStep(file_id=file_id, step_name=f"upload_to_{step}", status=status))


def _as(monkeypatch, user) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def _rows(db, file_id) -> list[tuple]:
    db.expire_all()
    rows = db.query(TrashedCopy).filter_by(file_id=file_id).order_by(TrashedCopy.id)
    return [(row.label, row.wanted, row.state, row.reason) for row in rows]


def test_the_choice_names_what_can_be_deleted_and_what_stays(client, db_session, world, monkeypatch):
    file_id = world["alice"]
    _delivered(db_session, file_id, _place(db_session, "alice", "EMAIL", "My mail"))
    _delivered(db_session, file_id, _place(db_session, "alice", "S3", "Switched off", is_active=False))
    _delivered(db_session, file_id, _place(db_session, "alice", "S3", "Never arrived"), status="failure")
    _delivered(db_session, file_id, _place(db_session, "alice", "VECTOR_DATABASE", "Index"))
    _delivered(db_session, file_id, world["bob-box"])
    db_session.commit()
    _as(monkeypatch, "alice")
    assert client.post("/api/files/copies", json={"file_ids": [file_id]}).json() == {
        "places": ["Box of alice"],
        "staying": ["My mail", "Switched off"],
        "others": True,  # without a name: what Bob connected is his business
        "proof_for": 0,
    }


def test_deliveries_from_before_personal_storages_count_too(db_session, world):
    old = _document(db_session, "alice", name="old.pdf")
    _delivered(db_session, old, "dropbox")
    _delivered(db_session, old, "nextcloud")
    db_session.commit()
    found = trashed_copies.find_places(db_session, [db_session.get(FileRecord, old)])
    assert (found.names, found.staying, found.others) == (["Box of alice"], ["Nextcloud"], False)


def test_without_the_choice_the_storages_are_left_alone(client, db_session, world, monkeypatch):
    _as(monkeypatch, "alice")
    assert client.delete(f"/api/files/{world['alice']}").status_code == 200
    assert _rows(db_session, world["alice"]) == [] and world["queued"] == []


@pytest.mark.parametrize("bulk", [False, True])
def test_deleted_everywhere_and_brought_back(client, db_session, world, monkeypatch, bulk):
    file_id = world["alice"]
    _as(monkeypatch, "alice")
    if bulk:
        answer = client.post("/api/files/bulk-delete?copies=true", json=[file_id])
    else:
        answer = client.delete(f"/api/files/{file_id}?copies=true")
    assert answer.status_code == 200
    assert world["queued"] == [(file_id, trashed_copies.UNDO_SECONDS)] and "alice.pdf" in Shelf.files
    (item,) = client.get("/api/trash").json()["items"]
    assert item["copies"] == [{"place": "Box of alice", "state": "open", "reason": None}] and item["copies_left"] == []
    # The document waits for its copies, so that a failure can still be seen and tried again.
    assert client.post("/api/trash/delete", json={"file_ids": [file_id]}).status_code == 409

    task_module.settle_trashed_copies.run(file_id)
    assert Shelf.files == {"bob.pdf", "zoe.pdf"}
    assert _rows(db_session, file_id) == [("Box of alice", "gone", "removed", None)]
    task_module.settle_trashed_copies.run(file_id)  # running it twice changes nothing
    assert Shelf.asked == ["look alice.pdf"]

    assert client.post("/api/trash/restore", json={"file_ids": [file_id]}).status_code == 200
    assert world["queued"][1:] == [(file_id, 0)]
    task_module.settle_trashed_copies.run(file_id)
    assert "alice.pdf" in Shelf.files and world["sent"] == []
    assert _rows(db_session, file_id) == [("Box of alice", "back", "returned", None)]
    # A second round works like the first one.
    client.delete(f"/api/files/{file_id}?copies=true")
    task_module.settle_trashed_copies.run(file_id)
    assert "alice.pdf" not in Shelf.files


def test_undo_right_after_deleting_does_not_touch_the_storage(client, db_session, world, monkeypatch):
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}?copies=true")
    client.post("/api/trash/restore", json={"file_ids": [world["alice"]]})
    task_module.settle_trashed_copies.run(world["alice"])
    assert Shelf.asked == [] and world["sent"] == [] and "alice.pdf" in Shelf.files


@pytest.mark.parametrize("error", [None, RuntimeError("the storage has emptied its trash")])
def test_a_copy_that_cannot_be_restored_is_filed_again(client, db_session, world, monkeypatch, tmp_path, error):
    def put(self, item):
        if error:
            raise error
        return False

    monkeypatch.setattr(Shelf, "put", put)
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}?copies=true")
    trashed_copies.settle(world["alice"])
    client.post("/api/trash/restore", json={"file_ids": [world["alice"]]})
    trashed_copies.settle(world["alice"])
    assert world["sent"] == [(str(tmp_path / "processed/alice.pdf"), world["alice-box"], world["alice"])]


def test_a_restore_while_the_worker_deletes_brings_the_copy_back(client, db_session, world, monkeypatch):
    file_id = world["alice"]
    take = Shelf.take

    def slow(self, item):
        done = take(self, item)
        assert client.post("/api/trash/restore", json={"file_ids": [file_id]}).status_code == 200
        return done

    monkeypatch.setattr(Shelf, "take", slow)
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{file_id}?copies=true")
    trashed_copies.settle(file_id)
    assert "alice.pdf" in Shelf.files and _rows(db_session, file_id)[0][1:3] == ("back", "returned")


def test_a_worker_that_was_stopped_after_deleting_leaves_a_way_back(client, db_session, world, monkeypatch):
    file_id = world["alice"]
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{file_id}?copies=true")
    row = db_session.query(TrashedCopy).one()
    row.state, row.undo = "working", json.dumps({"name": "alice.pdf"})
    db_session.commit()
    Shelf.files.discard("alice.pdf")
    trashed_copies.settle(file_id)
    assert Shelf.asked == []  # another worker may still be at it
    row.updated_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    db_session.commit()
    trashed_copies.settle(file_id)
    assert _rows(db_session, file_id)[0][2] == "removed"


def test_what_must_not_be_deleted_stays_with_the_reason(client, db_session, world, monkeypatch):
    monkeypatch.setattr(Shelf, "problem", CopyKept(KEPT_CHANGED))
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}?copies=true")
    trashed_copies.settle(world["alice"])
    (item,) = client.get("/api/trash").json()["items"]
    assert item["copies"] == [{"place": "Box of alice", "state": "kept", "reason": "changed"}]
    assert item["copies_left"] == [] and "alice.pdf" in Shelf.files


def test_a_copy_that_another_document_uses_stays(client, db_session, world, monkeypatch):
    twin = _document(db_session, "alice", name="twin.pdf")
    db_session.get(FileRecord, twin).processed_file_path = "older/alice.pdf"
    _delivered(db_session, twin, world["alice-box"])
    db_session.commit()
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}?copies=true")
    trashed_copies.settle(world["alice"])
    assert _rows(db_session, world["alice"])[0][2:] == ("kept", "shared") and Shelf.asked == []


def test_an_address_in_the_own_network_is_not_called(client, db_session, world, monkeypatch):
    monkeypatch.setattr(trashed_copies, "find_blocked_integration_host", lambda itype, cfg: "10.0.0.1")
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}?copies=true")
    trashed_copies.settle(world["alice"])
    assert _rows(db_session, world["alice"])[0][2:] == ("kept", "blocked") and Shelf.asked == []


def test_a_storage_that_is_down_is_tried_again_and_then_reported_once(client, db_session, world, monkeypatch):
    file_id = world["alice"]
    monkeypatch.setattr(Shelf, "problem", ConnectionError("down"))
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{file_id}?copies=true")
    assert trashed_copies.settle(file_id).popitem()[1] == "open"
    for _ in range(2):
        assert trashed_copies.settle(file_id, last_try=True).popitem()[1] == "failed"
        task_module._say_failed(file_id)
        (item,) = client.get("/api/trash").json()["items"]
        assert item["copies"][0]["state"] == "failed" and item["copies_left"] == ["Box of alice"]
        assert client.post("/api/trash/copies", json={"file_ids": [file_id]}).json()["queued_ids"] == [file_id]
    assert db_session.query(InAppNotification).filter_by(owner_id="alice").count() == 1
    monkeypatch.setattr(Shelf, "problem", None)
    trashed_copies.settle(file_id)
    assert _rows(db_session, file_id)[0][2] == "removed"


def test_copies_can_still_be_deleted_from_the_trash(client, db_session, world, monkeypatch):
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}")
    (item,) = client.get("/api/trash").json()["items"]
    assert (item["copies"], item["copies_left"]) == ([], ["Box of alice"])
    assert client.post("/api/trash/copies", json={"file_ids": [world["alice"]]}).status_code == 200
    trashed_copies.settle(world["alice"])
    assert "alice.pdf" not in Shelf.files


def test_the_purge_waits_a_day_for_the_copies_and_queues_lost_ones(client, db_session, world, monkeypatch):
    monkeypatch.setattr("app.tasks.trash_purge.SessionLocal", database.SessionLocal)
    file_id = world["alice"]
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{file_id}?copies=true")
    record = trash.with_trashed(db_session.query(FileRecord)).filter_by(id=file_id).one()
    record.deleted_at = datetime.now(timezone.utc) - timedelta(days=40)
    row = db_session.query(TrashedCopy).one()
    row.updated_at = datetime.now(timezone.utc) - timedelta(hours=7)
    db_session.commit()
    world["queued"].clear()
    assert purge_trash.run() == 0 and world["queued"] == [(file_id, 0)]
    row.updated_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db_session.commit()
    assert purge_trash.run() == 1
    assert db_session.query(TrashedCopy).count() == 0


@pytest.mark.security
@pytest.mark.parametrize("user", ["bob", "zoe"])
def test_nobody_reaches_the_copies_of_somebody_else(client, db_session, world, monkeypatch, user):
    file_id = world["alice"]
    _as(monkeypatch, user)
    assert client.post("/api/files/copies", json={"file_ids": [file_id]}).json() == {
        "places": [],
        "staying": [],
        "others": False,
        "proof_for": 0,
    }
    assert client.delete(f"/api/files/{file_id}?copies=true").status_code in (403, 404)
    assert client.post("/api/files/bulk-delete?copies=true", json=[file_id]).status_code in (403, 404)
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{file_id}")
    _as(monkeypatch, user)
    assert client.post("/api/trash/copies", json={"file_ids": [file_id]}).status_code == 404
    assert _rows(db_session, file_id) == [] and world["queued"] == []


@pytest.mark.security
def test_a_copy_that_somebody_else_received_is_theirs(client, db_session, world, monkeypatch):
    _delivered(db_session, world["alice"], world["bob-box"])
    db_session.commit()
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}?copies=true")
    assert [row[0] for row in _rows(db_session, world["alice"])] == ["Box of alice"]
    # Not even when the storage changes hands before the worker comes.
    db_session.get(UserIntegration, world["alice-box"]).owner_id = "bob"
    db_session.commit()
    trashed_copies.settle(world["alice"], last_try=True)
    assert Shelf.asked == [] and _rows(db_session, world["alice"])[0][2] == "failed"


def test_legal_hold_and_the_switch_for_deleting_count_here_too(client, db_session, world, monkeypatch):
    _as(monkeypatch, "alice")
    client.delete(f"/api/files/{world['alice']}")
    body = {"file_ids": [world["alice"]]}
    trash.with_trashed(db_session.query(FileRecord)).filter_by(id=world["alice"]).one().legal_hold = True
    db_session.commit()
    assert client.post("/api/trash/copies", json=body).status_code == 409
    monkeypatch.setattr(settings, "allow_file_delete", False)
    assert client.post("/api/trash/copies", json=body).status_code == 403
