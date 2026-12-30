"""Existing documents for a newly connected storage: which ones, the question, and the run that copies them."""

import itertools
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.integrations import _get_owner_id
from app.main import app
from app.models import (
    DocumentRecipient,
    DocumentSplitProposal,
    FileProcessingStep,
    FileRecord,
    ProcessingLog,
    SeparatorSheet,
    StorageCopy,
    Tribe,
    TribeMembership,
    TribeSettings,
    UserIntegration,
)
from app.services import storage_copies as sc
from app.utils.destination_rules import NO_TRIBE_CONSENT, describe_skip, skip_message
from app.utils.document_recipients import delivery_recipients, owner_gets_copy
from app.utils.tribe_scope import ensure_document_scope

SEND = "app.tasks.upload_to_user_integration.upload_to_user_integration.apply_async"
LONG_AGO = datetime.now(timezone.utc) - timedelta(days=30)
HOME, OTHER = "home", "other"


@pytest.fixture
def store(db_session: Session, tmp_path: Path):
    """Anna and Ben share the Tribe "home"; Ben and Carl share "other". Returns helpers."""
    db = db_session
    tenant, _own = ensure_document_scope(db, "anna")
    for user in ("ben", "carl"):
        ensure_document_scope(db, user)
    for tribe_id, people in ((HOME, ("anna", "ben")), (OTHER, ("ben", "carl"))):
        db.add(Tribe(id=tribe_id, tenant_id=tenant, name=tribe_id))
        db.flush()
        for person in people:
            db.add(TribeMembership(tenant_id=tenant, tribe_id=tribe_id, user_id=person, role="member"))
    db.commit()
    return Store(db, tmp_path)


class Store:
    def __init__(self, db: Session, folder: Path) -> None:
        self.db, self.folder, self.number = db, folder, itertools.count()

    def doc(self, owner: str = "anna", *, missing: bool = False, **values) -> FileRecord:
        path = self.folder / f"d{next(self.number)}.pdf"
        if not missing:
            path.write_bytes(b"%PDF-1.4")
        tenant, tribe = ensure_document_scope(self.db, owner)
        base = {
            "filehash": path.name,
            "original_filename": path.name,
            "local_filename": str(path),
            "processed_file_path": str(path),
            "file_size": 1_000_000,
            "owner_id": owner,
            "tenant_id": tenant,
            "tribe_id": tribe,
            "created_at": LONG_AGO,
        }
        record = FileRecord(**(base | values))
        self.db.add(record)
        self.db.commit()
        return record

    def give(self, record: FileRecord, person: str, reason: str = "addressee", tribe: str = HOME, sheet=None) -> None:
        self.db.add(DocumentRecipient(file_id=record.id, user_id=person, tribe_id=tribe, reason=reason, sheet_id=sheet))
        self.db.commit()

    def storage(self, owner: str = "anna", state: str | None = "offered", kind: str = "DROPBOX", **values):
        config = {"folder": "/Post", "tribe_deliveries": False} | values.pop("config", {})
        row = UserIntegration(
            **{
                "owner_id": owner,
                "direction": "DESTINATION",
                "integration_type": kind,
                "name": "My box",
                "config": json.dumps(config),
                "credentials": "x",
                "is_active": True,
            }
            | values
        )
        self.db.add(row)
        self.db.flush()
        if state:
            self.db.add(StorageCopy(owner_id=owner, integration_id=row.id, state=state))
        self.db.commit()
        return row

    def step(self, record: FileRecord, storage: UserIntegration, status: str, **values) -> FileProcessingStep:
        name = f"upload_to_user_integration_{storage.id}"
        row = self.db.query(FileProcessingStep).filter_by(file_id=record.id, step_name=name).first()
        if row is None:
            row = FileProcessingStep(file_id=record.id, step_name=name)
            self.db.add(row)
        row.status = status
        row.completed_at = None if status == "pending" else datetime.now(timezone.utc)
        for key, value in values.items():
            setattr(row, key, value)
        self.db.commit()
        return row

    def ids(self, storage: UserIntegration, tribe: bool = True) -> set[int]:
        return {i for (i,) in sc._to_copy(self.db.query(FileRecord.id), storage, tribe=tribe)}

    def copy(self, storage: UserIntegration) -> StorageCopy:
        self.db.expire_all()
        return self.db.query(StorageCopy).filter_by(integration_id=storage.id).one()

    def run(self, storage: UserIntegration) -> list[int]:
        """One round of the background job; returns the ids of the queued documents."""
        with patch(SEND) as send:
            sc.advance(self.db, self.copy(storage).id, time.monotonic() + 60)
        return [call.kwargs["args"][2] for call in send.call_args_list]


@pytest.mark.integration
class TestWhichDocuments:
    def test_own_documents_without_leftovers(self, store):
        storage = store.storage()
        good, whole = store.doc(), store.doc()
        store.doc("ben")
        store.doc(is_duplicate=True)
        store.doc(superseded_by_id=good.id)
        store.doc(processed_file_path=None)
        store.doc(assignment_pending=True)
        store.doc(deleted_at=LONG_AGO)
        split = store.doc()
        for record, keep in ((split, False), (whole, True)):
            store.db.add(
                DocumentSplitProposal(file_id=record.id, status="applied", detector_version=1, keep_whole=keep)
            )
        store.db.commit()
        store.step(store.doc(), storage, "success")
        store.step(store.doc(), storage, "failure")
        assert store.ids(storage) == {good.id, whole.id}

    def test_documents_kept_only_in_docuelevate_are_included(self, store):
        """They were imported without delivery; the person now asks for all of them."""
        record = store.doc(delivery_suppressed=True)
        assert store.ids(store.storage()) == {record.id}

    def test_same_people_as_the_normal_filing(self, store):
        """Every mix of owner, privacy, level, reason, sheet, Tribe and intake: SQL and Python agree."""
        for sheet, author in (("by-owner", "ben"), ("by-other", "anna")):
            store.db.add(
                SeparatorSheet(
                    id=sheet,
                    tenant_id=ensure_document_scope(store.db, "ben")[0],
                    tribe_id=HOME,
                    recipient_id="anna",
                    created_by=author,
                )
            )
        store.db.add(TribeSettings(tribe_id=HOME, file_owner_copies=False))
        store.db.commit()
        for private, level, reason, sheet, tribe, intake in itertools.product(
            (False, True),
            (None, "E"),
            ("addressee", "carveout", "separator_sheet"),
            (None, "by-owner", "by-other"),
            (HOME, OTHER),  # Anna is no member of the other one
            (False, True),
        ):
            values = {"is_private": private, "protection_level": level, "tribe_intake": intake}
            record = store.doc("ben", **(values | ({"tribe_id": HOME} if intake else {})))
            store.give(record, "anna", reason, tribe, sheet)
        for_both = store.doc("ben")
        store.give(for_both, "anna")
        store.give(for_both, "ben")
        everything = [i for (i,) in store.db.query(FileRecord.id)]
        annas = {i for i in everything if "anna" in delivery_recipients(store.db, i)}
        bens = {i for i in everything if owner_gets_copy(store.db, i)}
        assert annas and annas != set(everything)
        assert for_both.id in bens and bens != set(everything)
        assert store.ids(store.storage("anna")) == annas
        assert store.ids(store.storage("ben")) == bens
        assert store.ids(store.storage("carl")) == set()

    def test_tribe_post_only_with_consent(self, store):
        storage, own = store.storage(), store.doc()
        letter = store.doc("ben")
        store.give(letter, "anna")
        intake = store.doc(tribe_intake=True, tribe_id=HOME)
        assert store.ids(storage, tribe=False) == {own.id}
        assert store.ids(storage, tribe=True) == {own.id, letter.id, intake.id}


@pytest.mark.integration
class TestRun:
    def test_from_question_to_done(self, store):
        storage = store.storage()
        first, second = store.doc(), store.doc()
        row = sc.act(store.db, "anna", storage.id, "start")
        assert (row.state, row.total, row.max_file_id) == ("running", 2, second.id)
        later = store.doc()  # arrives by the normal filing
        assert store.run(storage) == [second.id, first.id]  # newest first
        assert store.run(storage) == []  # nothing twice while they are open
        store.step(first, storage, "success")
        assert store.copy(storage).state == "running"
        store.step(second, storage, "success")
        with patch.object(sc, "create_in_app_notification") as told:
            store.run(storage)
        assert store.copy(storage).state == "done"
        told.assert_called_once()
        assert told.call_args.args[0] == "anna" and "2" in told.call_args.args[3]
        assert store.ids(storage) == {later.id}
        assert store.db.query(FileRecord).count() == 3  # nothing was deleted

    def test_batches(self, store, monkeypatch):
        monkeypatch.setattr(sc, "BATCH", 2)
        monkeypatch.setattr(sc, "MAX_OPEN", 3)
        storage = store.storage()
        for _ in range(5):
            store.doc()
        sc.act(store.db, "anna", storage.id, "start")
        assert [len(store.run(storage)) for _ in range(3)] == [2, 1, 0]

    def test_a_fresh_document_waits_for_the_normal_filing(self, store):
        storage, record = store.storage(), store.doc(created_at=datetime.now(timezone.utc))
        sc.act(store.db, "anna", storage.id, "start")
        assert store.run(storage) == []
        assert store.copy(storage).state == "running"
        record.created_at = LONG_AGO
        store.db.commit()
        assert store.run(storage) == [record.id]

    @pytest.mark.parametrize("change", [{"paused_at": LONG_AGO}, {"is_active": False}, {"credentials": None}])
    def test_waits_for_the_storage(self, store, change):
        storage = store.storage()
        store.doc()
        sc.act(store.db, "anna", storage.id, "start")
        for key, value in change.items():
            setattr(storage, key, value)
        store.db.commit()
        assert store.run(storage) == []
        assert store.copy(storage).state == "running"

    def test_pause_resume_and_end(self, store):
        storage, record = store.storage(), store.doc()
        sc.act(store.db, "anna", storage.id, "start")
        sc.act(store.db, "anna", storage.id, "pause")
        assert sc.running(store.db) == [] and store.run(storage) == []
        with pytest.raises(sc.StorageCopyError):
            sc.act(store.db, "anna", storage.id, "start")
        sc.act(store.db, "anna", storage.id, "resume")
        assert store.run(storage) == [record.id]
        sc.act(store.db, "anna", storage.id, "pause")
        assert sc.act(store.db, "anna", storage.id, "close").state == "closed"

    def test_stops_when_uploads_fail_and_goes_on_after_resume(self, store):
        storage = store.storage()
        records = [store.doc() for _ in range(sc.MAX_FAILURES)]
        sc.act(store.db, "anna", storage.id, "start")
        store.doc()
        for record in records:
            store.step(record, storage, "failure")
        store.run(storage)
        assert store.copy(storage).state == "stopped"
        sc.act(store.db, "anna", storage.id, "resume")
        store.run(storage)
        assert store.copy(storage).state == "done"  # old failures do not count again

    def test_missing_file_is_left_out(self, store):
        storage, record = store.storage(), store.doc(missing=True)
        sc.act(store.db, "anna", storage.id, "start")
        assert store.run(storage) == []
        assert store.db.query(FileProcessingStep).filter_by(file_id=record.id).one().status == "skipped"
        reason = store.db.query(ProcessingLog).filter_by(file_id=record.id).one().message
        assert "fehlt" in describe_skip(reason, "de")
        store.run(storage)
        assert store.copy(storage).state == "done"

    def test_queue_down_leaves_no_trace(self, store):
        storage, record = store.storage(), store.doc()
        sc.act(store.db, "anna", storage.id, "start")
        with patch(SEND, side_effect=ConnectionError):
            assert sc.advance(store.db, store.copy(storage).id, time.monotonic() + 60) == 0
        assert store.db.query(FileProcessingStep).count() == 0
        assert store.run(storage) == [record.id]

    def test_lost_upload_is_queued_again(self, store):
        storage, lost, deferred = store.storage(), store.doc(), store.doc()
        sc.act(store.db, "anna", storage.id, "start")
        store.run(storage)
        store.step(lost, storage, "pending", updated_at=LONG_AGO)
        store.step(deferred, storage, "pending", updated_at=LONG_AGO, error_message="destination_paused:auth")
        assert store.run(storage) == [lost.id]
        assert store.run(storage) == []

    def test_letters_turned_away_before_the_yes_are_copied_once(self, store):
        storage, letter = store.storage(), store.doc("ben")
        store.give(letter, "anna")
        step = store.step(letter, storage, "skipped", completed_at=LONG_AGO)
        store.db.add(
            ProcessingLog(
                file_id=letter.id, step_name=step.step_name, status="skipped", message=skip_message(NO_TRIBE_CONSENT)
            )
        )
        store.db.commit()
        sc.act(store.db, "anna", storage.id, "start", tribe=True)
        assert store.run(storage) == [letter.id]
        store.step(letter, storage, "skipped")  # another rule keeps it out now
        assert store.run(storage) == []
        assert store.copy(storage).state == "done"


@pytest.fixture
def api(client: TestClient):
    """Return a function that calls the API as somebody."""

    def call(user: str, method: str, path: str, **body):
        app.dependency_overrides[_get_owner_id] = lambda: user
        return client.request(method, path, json=body or None, headers={"Accept-Language": "en"})

    yield call
    app.dependency_overrides.pop(_get_owner_id, None)


@pytest.mark.integration
class TestApi:
    def _create(self, api, **values):
        body = {"direction": "DESTINATION", "integration_type": "WEBDAV", "name": "NAS"} | values
        body.setdefault("config", {"url": "https://dav.example.com", "folder": "/a"})
        with patch("app.api.integrations._validate_integration_hosts"), patch("app.api.integrations._check_quota"):
            answer = api("anna", "POST", "/api/integrations/", **body)
        assert answer.status_code == 201, answer.text
        return answer.json()

    def test_connecting_asks_and_starts_nothing(self, api, store):
        for _ in range(2):
            store.doc()
        letter = store.doc("ben")
        store.give(letter, "anna")
        new = self._create(api)
        (card,) = api("anna", "GET", "/api/storage-copies").json()
        assert card["state"] == "offered" and "NAS" in card["title"]
        assert card["lines"][0] == "Your own documents: 2 (about 2 MB)"
        assert "1 (about 1 MB)" in card["tribe"]["label"] and card["tribe"]["checked"] is False
        assert sc.running(store.db) == []

        answer = api("anna", "POST", f"/api/storage-copies/{new['id']}", action="start", tribe=True).json()
        assert answer["cards"][0]["progress"] == {"done": 0, "total": 3}
        store.db.expire_all()
        assert json.loads(store.db.get(UserIntegration, new["id"]).config)["tribe_deliveries"] is True
        assert api("anna", "POST", f"/api/storage-copies/{new['id']}", action="start").status_code == 409

    def test_no_means_only_new_documents_and_can_be_asked_again(self, api, store):
        store.doc()
        path = f"/api/storage-copies/{self._create(api)['id']}"
        assert api("anna", "POST", path, action="close").json()["cards"] == []
        assert api("anna", "GET", "/api/storage-copies").json() == []
        assert len(api("anna", "POST", path, action="offer").json()["cards"]) == 1

    def test_tribe_post_is_ticked_when_there_is_nothing_else(self, api, store):
        store.give(store.doc("ben"), "anna")
        store.storage()
        (card,) = api("anna", "GET", "/api/storage-copies").json()
        assert card["tribe"]["checked"] is True

    def test_nothing_to_ask(self, api, store):
        store.storage()
        store.storage(credentials=None)
        assert api("anna", "GET", "/api/storage-copies").json() == []
        assert sc.open_questions(store.db, "anna") == 0
        store.doc()
        assert len(api("anna", "GET", "/api/storage-copies").json()) == 1  # the other one is not signed in yet
        assert sc.open_questions(store.db, "anna") == 1

    def test_existing_destination_without_anything_left(self, api, store):
        storage = store.storage(state=None)
        store.step(store.doc(), storage, "success")
        answer = api("anna", "POST", f"/api/storage-copies/{storage.id}", action="offer").json()
        assert answer["cards"] == [] and answer["message"]

    @pytest.mark.parametrize(
        "values",
        [
            {"direction": "SOURCE"},
            {"kind": "EMAIL"},
            {"kind": "VECTOR_DATABASE"},
            {"config": {"project_ids": [1]}},
        ],
    )
    def test_not_for_other_integrations(self, api, store, values):
        storage = store.storage(state=None, **values)
        assert api("anna", "POST", f"/api/storage-copies/{storage.id}", action="offer").status_code == 404

    @pytest.mark.parametrize("stranger", ["ben", "carl"])  # same Tribe, and no common Tribe
    def test_other_people(self, api, store, stranger):
        store.doc()
        storage = store.storage()
        assert api(stranger, "GET", "/api/storage-copies").json() == []
        for action in ("offer", "start", "close"):
            answer = api(stranger, "POST", f"/api/storage-copies/{storage.id}", action=action)
            assert answer.status_code == 404
        assert store.copy(storage).state == "offered"

    def test_signed_out(self, client, monkeypatch):
        monkeypatch.setattr("app.api.integrations.get_current_owner_id", lambda request: None)
        assert client.get("/api/storage-copies").status_code == 401

    def test_deleting_the_destination_ends_it(self, api, store):
        storage = store.storage()
        assert api("anna", "DELETE", f"/api/integrations/{storage.id}").status_code == 204
        assert store.db.query(StorageCopy).count() == 0


@pytest.mark.integration
def test_job_goes_on_after_a_broken_run(store, db_session, monkeypatch):
    from app.tasks import storage_copies as task

    storages = [store.storage(), store.storage()]
    store.doc()
    for storage in storages:
        sc.act(store.db, "anna", storage.id, "start")
    real, seen = sc.advance, []

    def advance(db, copy_id, deadline):
        seen.append(copy_id)
        if len(seen) == 1:
            raise RuntimeError
        return real(db, copy_id, deadline)

    monkeypatch.setattr(sc, "advance", advance)
    with patch.object(task.database, "SessionLocal") as factory, patch(SEND):
        factory.return_value.__enter__.return_value = db_session
        assert task.queue_storage_copies() == {"queued": 1}


@pytest.mark.integration
def test_start_page_asks_until_answered(client, store, monkeypatch):
    """The start page leads to the question, for somebody who came through the guided setup."""
    from app.config import settings
    from tests.next_pages import signed_in

    for name, value in (("ui_interface_mode", "optional"), ("multi_user_enabled", True), ("auth_enabled", True)):
        monkeypatch.setattr(settings, name, value)
    storage = store.storage()
    store.doc()
    with signed_in(client, "anna"):
        assert 'class="askcard" href="/account/places"' in client.get("/").text
        sc.act(store.db, "anna", storage.id, "close")
        assert 'class="askcard" href="/account/places"' not in client.get("/").text


@pytest.mark.unit
def test_card_of_the_classic_start_page():
    from app.views.start_tasks import StartContext, build_start_tasks

    assert "storage_copy" not in {card["key"] for card in build_start_tasks(StartContext())}
    (card,) = [c for c in build_start_tasks(StartContext(storage_copies=1)) if c["key"] == "storage_copy"]
    assert (card["path"], card["count"]) == ("/account/places", 1)
