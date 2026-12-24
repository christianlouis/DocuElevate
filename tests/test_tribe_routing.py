"""Who may distribute a Tribe's post, whose storage it reaches, and its history with preview and undo (#1146)."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    DocumentRecipient,
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    LearnedIdentifier,
    RecipientProfile,
    Tenant,
    Tribe,
    TribeMembership,
    TribeRoutingChange,
    UserIntegration,
)
from app.services.document_places import places_for
from app.utils.destination_rules import members_taking_tribe_mail, takes_tribe_mail, tribe_blocked
from app.utils.tribe_history import forget_person, list_changes

pytestmark = pytest.mark.usefixtures("public_hosts")

TRIBE = "krakau"
API = f"/api/tribes/{TRIBE}"
JULIA = {"kind": "person", "label": "Julia", "user_id": "julia", "names": ["Julia Krakau"]}
LETTER = "Stadtwerke GmbH, Postfach 1, 20095 Hamburg\n{name}\nMusterweg 1\n20000 Hamburg\n\n" + "Lorem ipsum.\n" * 40


@pytest.fixture
def tribe(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add_all([Tribe(id=t, tenant_id="default", name=t) for t in (TRIBE, "other")])
    db_session.flush()
    people = (("christian", "admin"), ("paula", "routing_manager"), ("julia", "member"), ("emma", "member"))
    for user, role in people:
        db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=user, role=role))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="other", user_id="olga", role="routing_manager"))
    db_session.commit()
    return db_session


@pytest.fixture
def act_as(monkeypatch):
    """Sign in as the named person for the API and the pages."""

    def switch(user: str) -> None:
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: user)
        monkeypatch.setattr("app.views.tribe_manage.get_current_owner_id", lambda request: user)

    switch("christian")
    return switch


def _file(db: Session, owner: str = "christian", waiting: bool = True, **extra) -> FileRecord:
    values = {"local_filename": "scan.pdf", "tribe_intake": waiting, "assignment_pending": waiting, **extra}
    record = FileRecord(
        filehash="h", original_filename="scan.pdf", file_size=10, owner_id=owner, tenant_id="default",
        tribe_id=TRIBE, is_private=True, **values,
    )  # fmt: skip
    db.add(record)
    db.commit()
    return record


def _destination(db: Session, owner: str = "julia", **config) -> UserIntegration:
    row = UserIntegration(
        owner_id=owner,
        direction=IntegrationDirection.DESTINATION,
        integration_type=IntegrationType.DROPBOX,
        name="Dropbox",
        config=json.dumps({"folder": "/Post", **config}),
        credentials="{}",
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


# --- consent of the storage's owner -----------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("config", "owner", "intake", "blocked"),
    [
        ({}, "christian", False, False),  # from before the question existed
        ({"tribe_deliveries": True}, "christian", False, False),
        ({"tribe_deliveries": False}, "christian", False, True),
        ({"tribe_deliveries": False}, "julia", True, True),  # assigned to her from the shared scanner
        ({"tribe_deliveries": False}, "julia", False, False),  # her own
        ({"tribe_deliveries": "yes"}, "christian", False, True),  # damaged: rather not
    ],
)
def test_what_counts_as_tribe_mail(config, owner, intake, blocked) -> None:
    assert tribe_blocked(config, SimpleNamespace(owner_id=owner, tribe_intake=intake), "julia") is blocked


@pytest.fixture
def upload(db_session: Session, tmp_path):
    """Run the real upload task with a fake provider."""
    from app.tasks import upload_to_user_integration as module

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())

    def run(record: FileRecord, integration: UserIntegration):
        path = tmp_path / "scan.pdf"
        path.write_bytes(b"%PDF-1.4")
        module.upload_to_user_integration.request.id = "test"
        with (
            patch.object(module, "SessionLocal", factory),
            patch.object(module, "decrypt_value", side_effect=lambda value: value),
            patch.object(module, "find_blocked_integration_host", return_value=None),
            patch.object(module, "record_destination_link"),
            patch.object(module, "_queue_sidecar"),
            patch.object(module, "log_task_progress") as progress,
            patch.dict(module._UPLOAD_HANDLERS, {IntegrationType.DROPBOX: lambda *a: {"status": "Completed"}}),
        ):
            result = module.upload_to_user_integration.__wrapped__(
                file_path=str(path), integration_id=integration.id, file_id=record.id
            )
        return result["status"], progress.call_args.args[3]

    return run


@pytest.mark.integration
def test_withdrawn_consent_stops_the_next_upload(tribe: Session, upload) -> None:
    """The worker reads the answer right before the upload, so no restart is needed."""
    record = _file(tribe, waiting=False)
    tribe.add(DocumentRecipient(file_id=record.id, user_id="julia", tribe_id=TRIBE, reason="carveout"))
    destination = _destination(tribe, tribe_deliveries=True)
    assert upload(record, destination)[0] == "Completed"
    destination.config = json.dumps({"folder": "/Post", "tribe_deliveries": False})
    tribe.commit()
    assert upload(record, destination) == ("Skipped", "Skipped by rule: no_tribe_consent")
    assert upload(_file(tribe, "julia", waiting=False), destination)[0] == "Completed"


@pytest.mark.integration
def test_handed_over_document_only_goes_where_the_new_owner_agreed(tribe: Session, tmp_path) -> None:
    from app.tasks import send_to_all as module

    path = tmp_path / "scan.pdf"
    path.write_bytes(b"%PDF-1.4")
    yes, no = _destination(tribe), _destination(tribe, tribe_deliveries=False)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=tribe.get_bind())
    for from_tribe, expected in ((True, {yes.id}), (False, {yes.id, no.id})):
        with (
            patch.object(module, "SessionLocal", factory),
            patch.object(module, "log_task_progress"),
            patch("app.tasks.upload_to_user_integration.upload_to_user_integration.delay") as delay,
        ):
            module.send_to_user_destinations.__wrapped__(str(path), "julia", 1, from_tribe=from_tribe)
        assert {call.args[1] for call in delay.call_args_list} == expected


@pytest.mark.integration
def test_new_destination_starts_with_no_and_updates_keep_the_answer(client: TestClient, tribe, monkeypatch) -> None:
    from app.api.integrations import _get_owner_id
    from app.main import app

    app.dependency_overrides[_get_owner_id] = lambda: "julia"
    try:
        body = {"direction": "DESTINATION", "integration_type": "S3", "name": "S3", "config": {"bucket": "b"}}
        created = client.post("/api/integrations/", json=body).json()
        assert created["config"]["tribe_deliveries"] is False
        url = f"/api/integrations/{created['id']}"
        # A client that does not know the question changes something else.
        assert client.put(url, json={"config": {"bucket": "c"}}).json()["config"]["tribe_deliveries"] is False
        yes = client.put(url, json={"config": {"bucket": "c", "tribe_deliveries": True}}).json()
        assert yes["config"]["tribe_deliveries"] is True
        assert client.put(url, json={"config": {"bucket": "c", "tribe_deliveries": "x"}}).status_code == 400
        old = _destination(tribe)
        kept = client.put(f"/api/integrations/{old.id}", json={"config": {"folder": "/Neu"}}).json()
        assert "tribe_deliveries" not in kept["config"] and takes_tribe_mail(kept["config"])
        # The Tribe admin cannot reach the setting.
        app.dependency_overrides[_get_owner_id] = lambda: "christian"
        assert client.put(url, json={"config": {"tribe_deliveries": True}}).status_code == 404
    finally:
        app.dependency_overrides.pop(_get_owner_id, None)


@pytest.mark.integration
def test_admin_sees_only_whether_a_member_receives(client: TestClient, tribe, act_as) -> None:
    _destination(tribe, "julia", tribe_deliveries=False)
    _destination(tribe, "emma")
    assert members_taking_tribe_mail(tribe, ["julia", "emma", "christian"]) == {"emma"}
    rows = {row["user_id"]: row for row in client.get(f"{API}/members").json()}
    assert (rows["julia"]["takes_tribe_mail"], rows["emma"]["takes_tribe_mail"]) == (False, True)
    act_as("paula")
    assert all("takes_tribe_mail" not in row for row in client.get(f"{API}/members").json())
    assert [place.takes_tribe_mail for place in places_for(tribe, "julia")] == [False]


# --- routing managers -------------------------------------------------------------------------------------


@pytest.mark.integration
class TestRoutingManager:
    def test_distributes_but_does_not_open(self, client: TestClient, tribe, act_as, monkeypatch):
        monkeypatch.setattr("app.config.settings.multi_user_enabled", True)
        plain, secret = _file(tribe), _file(tribe, protection_level="D2")
        act_as("paula")
        items = {item["file_id"]: item for item in client.get(f"{API}/inbox").json()["items"]}
        assert (items[plain.id]["title"], items[plain.id]["can_open"]) == ("scan.pdf", False)
        assert (items[secret.id]["title"], items[secret.id]["original_filename"]) == (None, None)
        with patch("app.api.tribe_inbox._deliver_now", return_value=0):
            assert client.post(f"{API}/inbox/{plain.id}/assign", json={"user_ids": ["julia"]}).status_code == 200
        tribe.refresh(plain)
        assert plain.owner_id == "julia"
        assert client.post(f"{API}/carveout/profiles", json=JULIA).status_code == 201

    def test_runs_nothing_else(self, client: TestClient, tribe, act_as):
        member = tribe.query(TribeMembership).filter_by(tribe_id=TRIBE, user_id="julia").one()
        act_as("paula")
        policy = {"tribe_source_ai_policy": "all_consent"}
        assert client.put(f"{API}/ai-settings", json=policy).status_code == 403
        assert client.patch(f"{API}/members/{member.id}", json={"role": "admin"}).status_code == 403
        assert client.post(f"{API}/invitations", json={"invitee_id": "x@example.com"}).status_code == 403
        assert client.post(f"{API}/carveout/dry-run").status_code == 403
        assert client.get(f"{API}/carveout/deliveries").status_code == 403

    @pytest.mark.parametrize(("user", "status"), [("julia", 403), ("olga", 404)])
    def test_members_and_other_tribes_stay_out(self, client: TestClient, tribe, act_as, user, status):
        profile = client.post(f"{API}/carveout/profiles", json=JULIA).json()
        change = tribe.query(TribeRoutingChange).one()
        act_as(user)
        for method, path in (
            ("GET", "/inbox"),
            ("GET", "/carveout/profiles"),
            ("DELETE", f"/carveout/profiles/{profile['id']}"),
            ("GET", "/carveout/history"),
            ("POST", f"/carveout/history/{change.id}/undo"),
        ):
            assert client.request(method, API + path).status_code == status, path
        assert client.post(f"{API}/carveout/profiles/preview", json={"profile": JULIA}).status_code == status
        # Naming somebody else's objects through the own Tribe does not work either.
        if user == "olga":
            other = "/api/tribes/other/carveout"
            assert client.post(f"{other}/history/{change.id}/undo").status_code == 404
            body = {"profile_id": profile["id"]}
            assert client.post(f"{other}/profiles/preview", json=body).status_code == 404
            assert client.get(f"{other}/history").json() == {"total": 0, "items": []}

    def test_pages(self, client: TestClient, tribe, act_as):
        act_as("paula")
        for page in ("inbox", "carveout", "history"):
            assert client.get(f"/tribe/{TRIBE}/{page}", follow_redirects=False).status_code == 200
        assert "deliver_start" not in client.get(f"/tribe/{TRIBE}/carveout").text
        assert "/carveout/deliveries.csv" not in client.get(f"/tribe/{TRIBE}/carveout").text
        assert client.get(f"/tribe/{TRIBE}", follow_redirects=False).status_code == 302
        assert f"/tribe/{TRIBE}/history" in client.get("/tribe").text
        act_as("julia")
        for page in ("inbox", "carveout", "history"):
            assert client.get(f"/tribe/{TRIBE}/{page}", follow_redirects=False).status_code == 302


# --- preview, history, undo -------------------------------------------------------------------------------


@pytest.mark.integration
class TestPreview:
    def test_shows_the_difference_and_stores_nothing(self, client: TestClient, tribe, act_as):
        letter = _file(tribe, ocr_text=LETTER.format(name="Frau Julia Krakau"))
        _file(tribe, ocr_text=LETTER.format(name="Herrn Max Muster"))
        _file(tribe, ocr_text=LETTER.format(name="Frau Julia Krakau"), waiting=False)
        url = f"{API}/carveout/profiles/preview"
        data = client.post(url, json={"profile": JULIA}).json()
        assert data["checked"] == 2 and [row["file_id"] for row in data["changed"]] == [letter.id]
        assert data["changed"][0]["before"]["people"] == []
        assert data["changed"][0]["after"] == {"clear": True, "people": ["julia"]}
        tribe.expire_all()
        assert tribe.query(RecipientProfile).count() == 0 and tribe.query(TribeRoutingChange).count() == 0
        assert tribe.get(FileRecord, letter.id).owner_id == "christian"

    def test_removal(self, client: TestClient, tribe, act_as):
        _file(tribe, ocr_text=LETTER.format(name="Frau Julia Krakau"))
        profile = client.post(f"{API}/carveout/profiles", json=JULIA).json()
        url = f"{API}/carveout/profiles/preview"
        data = client.post(url, json={"profile_id": profile["id"]}).json()
        assert data["changed"][0]["after"]["people"] == []
        assert tribe.query(RecipientProfile).count() == 1
        assert client.post(url, json={}).status_code == 400


def _history(client: TestClient) -> list[dict]:
    return client.get(f"{API}/carveout/history").json()["items"]


@pytest.mark.integration
class TestHistory:
    def test_profile_changes_can_be_undone_in_order(self, client: TestClient, tribe, act_as):
        profiles = f"{API}/carveout/profiles"
        created = client.post(profiles, json=JULIA).json()
        client.put(f"{profiles}/{created['id']}", json={**JULIA, "names": ["Julia K."]})
        client.put(f"{profiles}/{created['id']}", json={**JULIA, "names": ["Julia K."]})  # nothing new
        client.delete(f"{profiles}/{created['id']}")
        deleted, updated, first = _history(client)
        assert [e["action"] for e in (first, updated, deleted)] == [
            "profile_created",
            "profile_updated",
            "profile_deleted",
        ]
        undo = lambda entry: client.post(f"{API}/carveout/history/{entry['id']}/undo")  # noqa: E731
        assert undo(updated).status_code == 409  # the newer change comes first
        assert undo(deleted).status_code == 200
        assert client.get(profiles).json()[0]["names"] == ["Julia K."]
        assert undo(deleted).status_code == 409
        assert undo(updated).status_code == 200
        assert client.get(profiles).json()[0]["names"] == ["Julia Krakau"]
        newest = _history(client)[0]
        assert newest["undoes"] == updated["id"] and newest["actor"] == "christian"
        assert next(e for e in _history(client) if e["id"] == updated["id"])["undone"] is True

    def test_policy_and_roles_belong_to_admins(self, client: TestClient, tribe, act_as):
        member = tribe.query(TribeMembership).filter_by(tribe_id=TRIBE, user_id="emma").one()
        client.put(f"{API}/ai-settings", json={"tribe_source_ai_policy": "all_consent"})
        client.put(f"{API}/ai-settings", json={"tribe_source_ai_policy": "all_consent"})
        client.patch(f"{API}/members/{member.id}", json={"role": "routing_manager"})
        role, policy = _history(client)
        assert (role["action"], role["can_undo"]) == ("role", False)
        assert client.post(f"{API}/carveout/history/{role['id']}/undo").status_code == 409
        act_as("paula")
        assert [(e["action"], e["can_undo"]) for e in _history(client)] == [("ai_policy", False)]
        assert client.post(f"{API}/carveout/history/{policy['id']}/undo").status_code == 403
        act_as("christian")
        assert client.post(f"{API}/carveout/history/{policy['id']}/undo").status_code == 200
        assert client.get(f"{API}/ai-settings").json()["tribe_source_ai_policy"] == "default_on"

    def test_forgotten_number_comes_back_without_showing_its_hash(self, client: TestClient, tribe, act_as):
        row = LearnedIdentifier(tribe_id=TRIBE, user_id="julia", kind="customer", digest="secret-hash", hint="…1234")
        tribe.add(row)
        tribe.commit()
        assert client.delete(f"{API}/inbox/learned/{row.id}").status_code == 204
        response = client.get(f"{API}/carveout/history")
        assert "secret-hash" not in response.text and "…1234" in response.json()["items"][0]["before"]["hint"]
        change_id = response.json()["items"][0]["id"]
        assert client.post(f"{API}/carveout/history/{change_id}/undo").status_code == 200
        assert tribe.query(LearnedIdentifier).one().digest == "secret-hash"

    def test_every_decision_names_actor_reason_and_rules(self, client: TestClient, tribe, act_as):
        from app.utils.learned_identifiers import learn, route_waiting

        client.post(f"{API}/carveout/profiles", json=JULIA)
        rule = tribe.query(TribeRoutingChange).one().id
        text = "Kundennummer: 4711-0815-99"
        by_hand = _file(tribe, ocr_text=text)
        with patch("app.api.tribe_inbox._deliver_now", return_value=0):
            client.post(f"{API}/inbox/{by_hand.id}/assign", json={"user_ids": ["julia", "emma"]})
        entry = _history(client)[0]
        assert (entry["action"], entry["actor"], entry["target_id"]) == ("assigned", "christian", str(by_hand.id))
        assert entry["after"]["recipients"] == ["julia", "emma"] and entry["after"]["rules_version"] == rule
        assert entry["can_undo"] is False and "scan.pdf" not in json.dumps(entry)

        known = _file(tribe, "julia", ocr_text=text, assignment_pending=False)
        assert learn(tribe, known)
        waiting = _file(tribe, ocr_text=text)
        assert route_waiting(tribe, waiting) == "julia"
        tribe.commit()
        entry = _history(client)[0]
        assert (entry["actor"], entry["after"]["reason"]) == (None, "learned_identifier")
        assert entry["after"]["evidence"] and "4711" not in json.dumps(entry)

    def test_deleted_account_leaves_the_history(self, client: TestClient, tribe, act_as):
        client.post(f"{API}/carveout/profiles", json=JULIA)
        household = {"kind": "household", "label": "Alle", "names": ["Familie"], "member_ids": ["julia", "emma"]}
        client.post(f"{API}/carveout/profiles", json=household)
        client.post(f"{API}/carveout/profiles", json={**JULIA, "user_id": "emma", "label": "Emma"})
        assert forget_person(tribe, "julia") == 2
        forget_person(tribe, "christian")
        left = list_changes(tribe, TRIBE, admin=True, limit=10, offset=0)["items"]
        assert [(e["after"]["user_id"], e["actor"]) for e in left] == [("emma", None)]
