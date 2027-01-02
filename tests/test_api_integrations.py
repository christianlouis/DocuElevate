"""Tests for the per-user integrations API (app/api/integrations.py)."""

import json
import unittest.mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models import DropboxImportJob, SubscriptionPlan, UserIntegration, UserProfile
from app.utils.encryption import decrypt_value, encrypt_value

# Made-up test hostnames must not hit the DNS-based SSRF check.
pytestmark = pytest.mark.usefixtures("public_hosts")

# ---------------------------------------------------------------------------
# Test data constants
# ---------------------------------------------------------------------------

_OWNER = "test_user@example.com"
_OTHER_OWNER = "other_user@example.com"

_IMAP_SOURCE = {
    "direction": "SOURCE",
    "integration_type": "IMAP",
    "name": "Work Gmail",
    "config": {"host": "imap.gmail.com", "port": 993, "username": "work@example.com", "use_ssl": True},
    "credentials": {"password": "s3cr3t"},
    "is_active": True,
}

_S3_DESTINATION = {
    "direction": "DESTINATION",
    "integration_type": "S3",
    "name": "Archive Bucket",
    "config": {"bucket": "my-bucket", "region": "us-east-1"},
    "credentials": {
        "access_key_id": "AKIAIOSFODNN7EXAMPLE",
        "secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    },
    "is_active": True,
}

_NOTION_DESTINATION = {
    "direction": "DESTINATION",
    "integration_type": "NOTION",
    "name": "Knowledge Base",
    "config": {"data_source_id": "00000000-0000-4000-8000-000000000001"},
    "credentials": {"api_token": "notion-secret"},
    "is_active": True,
}


# ---------------------------------------------------------------------------
# Shared fixture helpers
# ---------------------------------------------------------------------------


def _make_profile(session, owner: str = _OWNER, tier: str = "business") -> UserProfile:
    """Create a UserProfile row for the given user and tier."""
    profile = UserProfile(user_id=owner, subscription_tier=tier)
    session.add(profile)
    session.commit()
    session.refresh(profile)
    return profile


def _make_plan(
    session,
    tier: str = "business",
    max_storage_destinations: int = 10,
    max_mailboxes: int = 0,
) -> SubscriptionPlan:
    """Create a SubscriptionPlan row."""
    plan = SubscriptionPlan(
        plan_id=tier,
        name=tier.title(),
        price_monthly=7.99,
        price_yearly=76.99,
        max_storage_destinations=max_storage_destinations,
        max_mailboxes=max_mailboxes,
        is_active=True,
    )
    session.add(plan)
    session.commit()
    session.refresh(plan)
    return plan


@pytest.fixture()
def int_engine():
    """In-memory SQLite engine for integration tests."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    yield engine
    Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def int_session(int_engine):
    """DB session scoped to one test."""
    Session = sessionmaker(bind=int_engine)
    session = Session()
    yield session
    session.close()


def _seed_default_plan(engine, owner_id: str = _OWNER) -> None:
    """Seed a generous (business-tier) plan and profile for the given user.

    Called automatically by ``_make_client`` so that existing CRUD tests keep
    working after quota enforcement was added.
    """
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        if not session.query(SubscriptionPlan).filter(SubscriptionPlan.plan_id == "business").first():
            session.add(
                SubscriptionPlan(
                    plan_id="business",
                    name="Power",
                    price_monthly=7.99,
                    price_yearly=76.99,
                    max_storage_destinations=10,
                    max_mailboxes=0,  # 0 = unlimited for paid tiers
                    is_active=True,
                )
            )
        if not session.query(UserProfile).filter(UserProfile.user_id == owner_id).first():
            session.add(UserProfile(user_id=owner_id, subscription_tier="business"))
        session.commit()
    finally:
        session.close()


def _make_client(int_engine, owner_id: str = _OWNER):
    """Return a TestClient with *owner_id* injected as the authenticated user."""
    from app.api.integrations import _get_owner_id
    from app.main import app

    _seed_default_plan(int_engine, owner_id)

    def override_db():
        Session = sessionmaker(bind=int_engine)
        session = Session()
        try:
            yield session
        finally:
            session.close()

    def override_owner():
        return owner_id

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[_get_owner_id] = override_owner
    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture()
def int_client(int_engine):
    """TestClient authenticated as _OWNER."""
    yield from _make_client(int_engine, _OWNER)


# ---------------------------------------------------------------------------
# CRUD tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestCreateIntegration:
    """Tests for POST /api/integrations/."""

    def test_create_source_integration(self, int_client):
        """Create a SOURCE integration and verify the response."""
        resp = int_client.post("/api/integrations/", json=_IMAP_SOURCE)
        assert resp.status_code == 201
        data = resp.json()
        assert data["direction"] == "SOURCE"
        assert data["integration_type"] == "IMAP"
        assert data["name"] == "Work Gmail"
        assert data["config"]["host"] == "imap.gmail.com"
        assert data["has_credentials"] is True
        # Credentials must never appear in the response
        assert "credentials" not in data
        assert "password" not in data

    def test_create_destination_integration(self, int_client):
        """Create a DESTINATION integration and verify the response."""
        resp = int_client.post("/api/integrations/", json=_S3_DESTINATION)
        assert resp.status_code == 201
        data = resp.json()
        assert data["direction"] == "DESTINATION"
        assert data["integration_type"] == "S3"
        assert data["has_credentials"] is True

    def test_notion_pdf_size_options_and_source_override(self, int_client: TestClient) -> None:
        """Persist attachment options and honor an explicit per-source opt-out."""
        source = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        config = {
            **_NOTION_DESTINATION["config"],
            "attach_pdf": True,
            "size_policy": "split",
            "shrink_pdf": True,
            "size_policy_overrides": {str(source["id"]): {"size_policy": "split", "shrink_pdf": False}},
        }
        created = int_client.post("/api/integrations/", json={**_NOTION_DESTINATION, "config": config})
        assert created.status_code == 201
        # A new destination takes nothing from the Tribe until its owner says so (#1146).
        config["tribe_deliveries"] = False
        assert created.json()["config"] == config
        path = f"/api/integrations/{created.json()['id']}"
        invalid = {**config, "attach_pdf": False, "size_policy": "stop"}
        assert int_client.put(path, json={"config": invalid}).status_code == 400
        assert int_client.get(path).json()["config"] == config

    @pytest.mark.parametrize("kind", ["EMAIL", "NOTION"])
    @pytest.mark.parametrize("use_override", [False, True])
    def test_shrink_requires_a_boolean(self, int_client: TestClient, kind: str, use_override: bool) -> None:
        """Strings such as 'false' must never opt a destination in to lossy conversion."""
        config = {"size_policy": "stop", "shrink_pdf": "false"}
        if use_override:
            config = {"size_policy_overrides": {"1": config}}
        payload = {"name": "Test", "direction": "DESTINATION", "integration_type": kind, "config": config}
        response = int_client.post("/api/integrations/", json=payload, headers={"Accept-Language": "de"})
        assert response.status_code == 400
        assert response.json()["detail"] == "shrink_pdf muss true oder false sein."

    def test_create_without_credentials(self, int_client):
        """Integration without credentials sets has_credentials to False."""
        payload = dict(_IMAP_SOURCE)
        payload["credentials"] = None
        resp = int_client.post("/api/integrations/", json=payload)
        assert resp.status_code == 201
        assert resp.json()["has_credentials"] is False

    def test_create_invalid_direction(self, int_client):
        """An unknown direction returns 400."""
        payload = dict(_IMAP_SOURCE, direction="INVALID")
        resp = int_client.post("/api/integrations/", json=payload)
        assert resp.status_code == 400

    def test_create_invalid_type(self, int_client):
        """An unknown integration_type returns 400."""
        payload = dict(_IMAP_SOURCE, integration_type="UNKNOWN_TYPE")
        resp = int_client.post("/api/integrations/", json=payload)
        assert resp.status_code == 400

    def test_credentials_are_encrypted_in_db(self, int_client, int_session):
        """Stored credentials must be encrypted (enc: prefix)."""
        resp = int_client.post("/api/integrations/", json=_IMAP_SOURCE)
        assert resp.status_code == 201
        rec = int_session.query(UserIntegration).first()
        assert rec is not None
        assert rec.credentials is not None
        assert rec.credentials.startswith("enc:")


@pytest.mark.integration
class TestListIntegrations:
    """Tests for GET /api/integrations/."""

    def test_list_empty(self, int_client):
        """No integrations returns empty list."""
        resp = int_client.get("/api/integrations/")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_list_returns_own_records(self, int_client, int_session):
        """Users only see their own integrations."""
        # Create an integration for _OWNER via the API client
        int_client.post("/api/integrations/", json=_IMAP_SOURCE)

        # Create an integration for a different owner directly in the DB
        other_integration = UserIntegration(
            owner_id=_OTHER_OWNER,
            direction="DESTINATION",
            integration_type="S3",
            name="Archive Bucket",
            config='{"bucket": "other-bucket"}',
            is_active=True,
        )
        int_session.add(other_integration)
        int_session.commit()

        resp = int_client.get("/api/integrations/")
        assert resp.status_code == 200
        assert len(resp.json()) == 1
        assert resp.json()[0]["integration_type"] == "IMAP"

    def test_filter_by_direction(self, int_client):
        """direction query param filters results."""
        int_client.post("/api/integrations/", json=_IMAP_SOURCE)
        int_client.post("/api/integrations/", json=_S3_DESTINATION)

        resp = int_client.get("/api/integrations/?direction=SOURCE")
        assert resp.status_code == 200
        results = resp.json()
        assert len(results) == 1
        assert results[0]["direction"] == "SOURCE"

    def test_filter_by_integration_type(self, int_client):
        """integration_type query param filters results."""
        int_client.post("/api/integrations/", json=_IMAP_SOURCE)
        int_client.post("/api/integrations/", json=_S3_DESTINATION)

        resp = int_client.get("/api/integrations/?integration_type=S3")
        assert resp.status_code == 200
        results = resp.json()
        assert len(results) == 1
        assert results[0]["integration_type"] == "S3"

    def test_filter_invalid_direction_returns_400(self, int_client):
        """Unknown direction filter returns 400."""
        resp = int_client.get("/api/integrations/?direction=BAD")
        assert resp.status_code == 400

    def test_filter_invalid_type_returns_400(self, int_client):
        """Unknown integration_type filter returns 400."""
        resp = int_client.get("/api/integrations/?integration_type=BAD")
        assert resp.status_code == 400


@pytest.mark.integration
class TestGetIntegration:
    """Tests for GET /api/integrations/{id}."""

    def test_get_existing(self, int_client):
        """Retrieve a single integration by ID."""
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        resp = int_client.get(f"/api/integrations/{created['id']}")
        assert resp.status_code == 200
        assert resp.json()["id"] == created["id"]

    def test_get_not_found(self, int_client):
        """Non-existent ID returns 404."""
        resp = int_client.get("/api/integrations/9999")
        assert resp.status_code == 404

    def test_get_other_users_integration(self, int_client, int_session):
        """Cannot retrieve another user's integration."""
        other_integration = UserIntegration(
            owner_id=_OTHER_OWNER,
            direction="SOURCE",
            integration_type="IMAP",
            name="Other Mailbox",
            is_active=True,
        )
        int_session.add(other_integration)
        int_session.commit()
        resp = int_client.get(f"/api/integrations/{other_integration.id}")
        assert resp.status_code == 404


@pytest.mark.integration
class TestUpdateIntegration:
    """Tests for PUT /api/integrations/{id}."""

    def test_update_name(self, int_client):
        """Update the name of an integration."""
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        resp = int_client.put(f"/api/integrations/{created['id']}", json={"name": "Personal Gmail"})
        assert resp.status_code == 200
        assert resp.json()["name"] == "Personal Gmail"

    def test_update_config(self, int_client):
        """Update the config dict."""
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        new_config = {"host": "imap.new.com", "port": 143, "username": "new@example.com", "use_ssl": False}
        resp = int_client.put(f"/api/integrations/{created['id']}", json={"config": new_config})
        assert resp.status_code == 200
        assert resp.json()["config"]["host"] == "imap.new.com"

    def test_selecting_dropbox_watch_folder_schedules_true_up(self, int_client):
        source = {
            "direction": "SOURCE",
            "integration_type": "WATCH_FOLDER",
            "name": "Preprod Dropbox",
            "config": {
                "source_type": "dropbox",
                "folder_path": "",
                "true_up_existing": True,
                "preserve_source_files": True,
            },
            "is_active": True,
        }
        created = int_client.post("/api/integrations/", json=source).json()
        selected = dict(source["config"], folder_path="/Posteingang")

        with unittest.mock.patch(
            "app.tasks.dropbox_corpus_import.queue_dropbox_watch_sync",
            return_value={"status": "queued", "job_id": "job-1", "mode": "true-up"},
        ) as queue:
            response = int_client.put(f"/api/integrations/{created['id']}", json={"config": selected})

        assert response.status_code == 200
        queue.assert_called_once()
        assert queue.call_args.args[0] == created["id"]

    def test_final_folder_replaces_the_sync_the_sign_in_started(self, int_client, int_session):
        """The OAuth callback saves the grant first; the folder chosen afterwards must win (#1050)."""
        config = {"source_type": "dropbox", "folder_path": "/Typed", "true_up_existing": True}
        created = int_client.post(
            "/api/integrations/",
            json={"direction": "SOURCE", "integration_type": "WATCH_FOLDER", "name": "Dropbox", "config": config},
        ).json()
        url = f"/api/integrations/{created['id']}"
        grant = {"refresh_token": "grant", "app_key": "key", "app_secret": "secret"}

        def jobs() -> list[tuple[str, str]]:
            int_session.expire_all()
            return sorted((job.root_path, job.state) for job in int_session.query(DropboxImportJob))

        with unittest.mock.patch("app.tasks.dropbox_corpus_import.schedule_dropbox_corpus_import") as schedule:
            assert int_client.put(url, json={"credentials": grant}).status_code == 200
            assert jobs() == [("/Typed", "queued")]

            assert int_client.put(url, json={"config": {**config, "folder_path": "/Final"}}).status_code == 200
            assert jobs() == [("/Final", "queued"), ("/Typed", "superseded")]
            assert schedule.call_count == 2

            # Clearing the folder stops the sync and starts nothing for the whole account.
            assert int_client.put(url, json={"config": {**config, "folder_path": ""}}).status_code == 200
            assert jobs() == [("/Final", "superseded"), ("/Typed", "superseded")]
            assert schedule.call_count == 2

    def test_new_sign_in_without_a_folder_starts_no_import(self, int_client, int_session):
        config = {"source_type": "dropbox", "folder_path": "", "true_up_existing": True}
        created = int_client.post(
            "/api/integrations/",
            json={"direction": "SOURCE", "integration_type": "WATCH_FOLDER", "name": "Dropbox", "config": config},
        ).json()
        grant = {"refresh_token": "grant", "app_key": "key", "app_secret": "secret"}
        response = int_client.put(f"/api/integrations/{created['id']}", json={"credentials": grant})
        assert response.status_code == 200
        assert int_session.query(DropboxImportJob).count() == 0

    def test_update_credentials_re_encrypts(self, int_client, int_session):
        """Updating credentials stores the new value encrypted."""
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        first_enc = int_session.query(UserIntegration).get(created["id"]).credentials

        resp = int_client.put(f"/api/integrations/{created['id']}", json={"credentials": {"password": "new_password"}})
        assert resp.status_code == 200
        int_session.expire_all()
        second_enc = int_session.query(UserIntegration).get(created["id"]).credentials
        # Both must be encrypted
        assert second_enc.startswith("enc:")
        # They should be different ciphertexts (Fernet uses random IV)
        assert first_enc != second_enc

    def test_update_is_active(self, int_client):
        """Deactivate an integration."""
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        resp = int_client.put(f"/api/integrations/{created['id']}", json={"is_active": False})
        assert resp.status_code == 200
        assert resp.json()["is_active"] is False

    def test_update_not_found(self, int_client):
        """Updating a non-existent integration returns 404."""
        resp = int_client.put("/api/integrations/9999", json={"name": "Ghost"})
        assert resp.status_code == 404

    def test_update_clears_last_error(self, int_client, int_session):
        """Updating an integration resets last_error."""
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        rec = int_session.query(UserIntegration).get(created["id"])
        rec.last_error = "Previous failure"
        int_session.commit()

        int_client.put(f"/api/integrations/{created['id']}", json={"name": "Updated"})
        int_session.expire_all()
        rec = int_session.query(UserIntegration).get(created["id"])
        assert rec.last_error is None


@pytest.mark.integration
class TestDeleteIntegration:
    """Tests for DELETE /api/integrations/{id}."""

    def test_delete_existing(self, int_client, int_session):
        """Delete an integration and confirm it is removed from the DB."""
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        resp = int_client.delete(f"/api/integrations/{created['id']}")
        assert resp.status_code == 204
        assert int_session.query(UserIntegration).get(created["id"]) is None

    def test_failed_deliveries_to_a_deleted_destination_are_skipped(self, int_client, int_session):
        """Nothing can be sent there any more; other destinations and other accounts keep their state."""
        from app.models import FileProcessingStep, FileRecord

        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        gone, kept = f"upload_to_user_integration_{created['id']}", "upload_to_user_integration_999"
        steps = {}
        for owner in (_OWNER, _OTHER_OWNER):
            file = FileRecord(
                filehash=owner, original_filename="a.pdf", local_filename="a", file_size=1, owner_id=owner
            )
            int_session.add(file)
            int_session.flush()
            for name, status in ((gone, "failure"), (kept, "failure")):
                steps[owner, name] = FileProcessingStep(file_id=file.id, step_name=name, status=status)
                int_session.add(steps[owner, name])
        int_session.commit()
        assert int_client.delete(f"/api/integrations/{created['id']}").status_code == 204
        int_session.expire_all()
        assert steps[_OWNER, gone].status == "skipped"
        assert steps[_OWNER, kept].status == steps[_OTHER_OWNER, gone].status == "failure"

    def test_delete_not_found(self, int_client):
        """Deleting a non-existent integration returns 404."""
        resp = int_client.delete("/api/integrations/9999")
        assert resp.status_code == 404

    def test_delete_other_users_integration(self, int_client, int_session):
        """Cannot delete another user's integration."""
        other_integration = UserIntegration(
            owner_id=_OTHER_OWNER,
            direction="SOURCE",
            integration_type="IMAP",
            name="Other Mailbox",
            is_active=True,
        )
        int_session.add(other_integration)
        int_session.commit()
        resp = int_client.delete(f"/api/integrations/{other_integration.id}")
        assert resp.status_code == 404


@pytest.mark.integration
class TestIntegrationCredentialIsolation:
    """Stored credentials must never be returned to the browser."""

    def test_decrypted_credentials_endpoint_does_not_exist(self, int_client):
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()
        resp = int_client.get(f"/api/integrations/{created['id']}/credentials")
        assert resp.status_code == 404

    def test_saved_connection_test_decrypts_only_on_server(self, int_client):
        mock_test = unittest.mock.MagicMock(return_value={"success": True, "message": "IMAP connection successful"})
        created = int_client.post("/api/integrations/", json=_IMAP_SOURCE).json()

        with unittest.mock.patch.dict("app.api.integrations._CONNECTION_TESTERS", {"IMAP": mock_test}):
            resp = int_client.post(f"/api/integrations/{created['id']}/test")

        assert resp.status_code == 200
        assert resp.json()["success"] is True
        assert "s3cr3t" not in resp.text
        mock_test.assert_called_once()

    def test_notion_connection_test_receives_only_server_decrypted_token(self, int_client, int_session):
        """Notion tokens are encrypted at rest and only decrypted for the connection test."""
        mock_test = unittest.mock.MagicMock(return_value={"success": True, "message": "Notion connection ready"})
        created = int_client.post("/api/integrations/", json=_NOTION_DESTINATION)
        assert created.status_code == 201
        record = int_session.query(UserIntegration).get(created.json()["id"])
        assert record.credentials is not None and record.credentials.startswith("enc:")

        with unittest.mock.patch.dict("app.api.integrations._CONNECTION_TESTERS", {"NOTION": mock_test}):
            response = int_client.post(f"/api/integrations/{created.json()['id']}/test")

        assert response.status_code == 200
        assert "notion-secret" not in response.text
        config = {**_NOTION_DESTINATION["config"], "tribe_deliveries": False}
        mock_test.assert_called_once_with(config, {"api_token": "notion-secret"})

    @pytest.mark.parametrize(
        ("integration_type", "config", "redirected"),
        [
            ("DROPBOX", {"folder": "/Inbox"}, None),
            ("NOTION", {"data_source_id": "abc"}, None),
            ("S3", {"bucket": "docs", "region": "eu-west-1"}, {"endpoint_url": "https://evil.example.com"}),
            ("NEXTCLOUD", {"url": "https://cloud.example.com/dav"}, {"url": "https://evil.example.com"}),
            ("PAPERLESS", {"host": "https://paper.example.com"}, {"url": "https://evil.example.com"}),
            ("IMAP", {"host": "imap.example.com", "port": 993, "username": "a"}, {"use_ssl": False}),
        ],
    )
    def test_edit_form_without_new_credentials_uses_the_stored_ones(
        self, int_client, int_session, integration_type, config, redirected
    ):
        """The edit form never receives credentials, so its test uses the saved ones, but only for the saved target."""
        row = UserIntegration(
            owner_id=_OWNER,
            direction="SOURCE" if integration_type == "IMAP" else "DESTINATION",
            integration_type=integration_type,
            name="Saved",
            config=json.dumps(config),
            credentials=encrypt_value(json.dumps({"token": "stored-secret"})),
        )
        other = UserIntegration(
            owner_id="someone-else",
            direction=row.direction,
            integration_type=integration_type,
            name="Foreign",
            config=json.dumps(config),
            credentials=row.credentials,
        )
        int_session.add_all([row, other])
        int_session.commit()
        tester = unittest.mock.MagicMock(return_value={"success": True, "message": "ok"})
        body = {"integration_type": integration_type, "integration_id": row.id, "credentials": None}
        edited = {**config, "folder": "/Changed"}

        with unittest.mock.patch.dict("app.api.integrations._CONNECTION_TESTERS", {integration_type: tester}):
            resp = int_client.post("/api/integrations/test", json={**body, "config": edited})
            assert resp.json()["success"] is True
            assert "stored-secret" not in resp.text
            tester.assert_called_once_with(edited, {"token": "stored-secret"})

            foreign = {**body, "integration_id": other.id, "config": config}
            assert int_client.post("/api/integrations/test", json=foreign).status_code == 404
            if redirected:
                moved = {**body, "config": {**config, **redirected}}
                assert int_client.post("/api/integrations/test", json=moved).json()["code"] == "save_first"
            row.credentials_owner_id = "lender"
            int_session.commit()
            with unittest.mock.patch("app.api.integrations.is_borrowed_for", return_value=True):
                borrowed = int_client.post("/api/integrations/test", json={**body, "config": config})
            assert borrowed.status_code == 403
            tester.assert_called_once()


@pytest.mark.unit
class TestIntegrationModel:
    """Unit tests for the UserIntegration model and helper constants."""

    def test_integration_direction_constants(self):
        """IntegrationDirection has expected values."""
        from app.models import IntegrationDirection

        assert IntegrationDirection.SOURCE == "SOURCE"
        assert IntegrationDirection.DESTINATION == "DESTINATION"
        assert "SOURCE" in IntegrationDirection.ALL
        assert "DESTINATION" in IntegrationDirection.ALL

    def test_integration_type_constants(self):
        """IntegrationType has expected values."""
        from app.models import IntegrationType

        assert IntegrationType.IMAP == "IMAP"
        assert IntegrationType.S3 == "S3"
        assert IntegrationType.DROPBOX == "DROPBOX"
        assert IntegrationType.GOOGLE_DRIVE == "GOOGLE_DRIVE"
        assert IntegrationType.ONEDRIVE == "ONEDRIVE"
        assert IntegrationType.WEBDAV == "WEBDAV"
        assert IntegrationType.NEXTCLOUD == "NEXTCLOUD"
        assert IntegrationType.WATCH_FOLDER == "WATCH_FOLDER"
        assert IntegrationType.WEBHOOK == "WEBHOOK"
        assert IntegrationType.FTP == "FTP"
        assert IntegrationType.SFTP == "SFTP"
        assert IntegrationType.EMAIL == "EMAIL"
        assert IntegrationType.PAPERLESS == "PAPERLESS"
        assert IntegrationType.RCLONE == "RCLONE"

    def test_user_integration_tablename(self):
        """UserIntegration uses the correct table name."""
        assert UserIntegration.__tablename__ == "user_integrations"

    def test_user_integration_fields(self):
        """UserIntegration has all required columns."""
        cols = {c.key for c in UserIntegration.__table__.columns}
        expected = {
            "id",
            "owner_id",
            "direction",
            "integration_type",
            "name",
            "config",
            "credentials",
            "is_active",
            "last_used_at",
            "last_error",
            "created_at",
            "updated_at",
        }
        assert expected <= cols


@pytest.mark.unit
class TestCredentialHelpers:
    """Unit tests for the credential encode/decode helpers in integrations.py."""

    def test_encode_decode_round_trip(self):
        """Encoding then decoding returns the original dict."""
        from app.api.integrations import _decode_credentials, _encode_credentials

        original = {"password": "super_secret", "token": "abc123"}
        encoded = _encode_credentials(original)
        assert encoded is not None
        decoded = _decode_credentials(encoded)
        assert decoded == original

    def test_encode_none_returns_none(self):
        """Encoding None returns None."""
        from app.api.integrations import _encode_credentials

        assert _encode_credentials(None) is None

    def test_encode_empty_dict_returns_none(self):
        """Encoding an empty dict returns None."""
        from app.api.integrations import _encode_credentials

        assert _encode_credentials({}) is None

    def test_decode_none_returns_none(self):
        """Decoding None returns None."""
        from app.api.integrations import _decode_credentials

        assert _decode_credentials(None) is None

    def test_decode_empty_string_returns_none(self):
        """Decoding an empty string returns None."""
        from app.api.integrations import _decode_credentials

        assert _decode_credentials("") is None

    def test_decode_invalid_json_returns_none(self):
        """Decoding a non-JSON plaintext string returns None."""
        from app.api.integrations import _decode_credentials

        # A non-JSON plaintext string (no enc: prefix) that decrypt_value returns as-is
        assert _decode_credentials("not-valid-json") is None


@pytest.mark.unit
class TestImapPasswordEncryption:
    """Unit tests verifying that IMAP passwords are encrypted at rest."""

    def test_create_encrypts_password(self, int_engine):
        """Creating an IMAP account stores the password encrypted."""
        from app.api.imap_accounts import _get_owner_id
        from app.main import app
        from app.models import SubscriptionPlan, UserImapAccount, UserProfile

        Session = sessionmaker(bind=int_engine)

        def override_db():
            session = Session()
            try:
                yield session
            finally:
                session.close()

        def override_owner():
            return _OWNER

        # Seed a paid plan (max_mailboxes=0 means unlimited for paid) and profile
        setup_session = Session()
        plan = SubscriptionPlan(
            plan_id="paid",
            name="Paid",
            price_monthly=9.99,
            price_yearly=99.99,
            max_mailboxes=0,  # 0 = unlimited for paid plans
            is_active=True,
        )
        setup_session.add(plan)
        profile = UserProfile(user_id=_OWNER, subscription_tier="paid")
        setup_session.add(profile)
        setup_session.commit()
        setup_session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = override_owner
        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                payload = {
                    "name": "Test",
                    "host": "imap.example.com",
                    "port": 993,
                    "username": "user@example.com",
                    "password": "plaintext_password",
                    "use_ssl": True,
                    "delete_after_process": False,
                    "is_active": True,
                }
                resp = client.post("/api/imap-accounts/", json=payload)
                assert resp.status_code == 201

                # Verify the stored password is encrypted
                verify_session = Session()
                acct = verify_session.query(UserImapAccount).first()
                assert acct is not None
                assert acct.password != "plaintext_password"
                assert acct.password.startswith("enc:")
                verify_session.close()
        finally:
            app.dependency_overrides.clear()


@pytest.mark.integration
class TestRetiredEvernoteIntegration:
    """Evernote was retired (#1566): no new rows, and old rows stay switched off."""

    def test_create_is_rejected(self, int_client):
        payload = {
            "direction": "DESTINATION",
            "integration_type": "EVERNOTE",
            "name": "Personal Evernote",
            "config": {"notebook_guid": "notebook-user"},
            "credentials": {"auth_token": "USER-TOKEN"},
        }
        response = int_client.post("/api/integrations/", json=payload)
        assert response.status_code == 400

    def test_existing_row_cannot_be_reactivated(self, int_client, int_session):
        row = UserIntegration(
            owner_id=_OWNER,
            direction="DESTINATION",
            integration_type="EVERNOTE",
            name="Old Evernote",
            config=json.dumps({"notebook_guid": "nb"}),
            is_active=False,
        )
        int_session.add(row)
        int_session.commit()

        response = int_client.put(f"/api/integrations/{row.id}", json={"is_active": True})
        assert response.status_code == 409
        int_session.refresh(row)
        assert row.is_active is False

        renamed = int_client.put(f"/api/integrations/{row.id}", json={"name": "Archiv"})
        assert renamed.status_code == 200
        assert int_client.get("/api/integrations/").status_code == 200


# ---------------------------------------------------------------------------
# Quota enforcement tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestQuotaEnforcementDestinations:
    """Tests for destination quota enforcement on POST /api/integrations/."""

    def test_create_destination_blocked_at_limit(self, int_engine, int_session):
        """Users at the destination quota limit receive a 403."""
        _make_profile(int_session, tier="starter")
        _make_plan(int_session, tier="starter", max_storage_destinations=1, max_mailboxes=1)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                # First destination should succeed
                resp1 = client.post("/api/integrations/", json=_S3_DESTINATION)
                assert resp1.status_code == 201

                # Second destination should be blocked
                second = dict(_S3_DESTINATION, name="Second Bucket")
                resp2 = client.post("/api/integrations/", json=second)
                assert resp2.status_code == 403
                assert "limit" in resp2.json()["detail"].lower()
        finally:
            app.dependency_overrides.clear()

    def test_unlimited_destinations_flag_lifts_limit_for_that_user_only(self, int_engine, int_session):
        """The per-account switch lifts the cap for its owner; another user on the same plan stays capped."""
        profile = _make_profile(int_session, tier="starter")
        profile.unlimited_destinations = True
        int_session.commit()
        _make_profile(int_session, owner="other-user", tier="starter")
        _make_plan(int_session, tier="starter", max_storage_destinations=1, max_mailboxes=1)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        current = {"owner": _OWNER}
        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: current["owner"]

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                for i in range(3):
                    resp = client.post("/api/integrations/", json=dict(_S3_DESTINATION, name=f"Bucket {i}"))
                    assert resp.status_code == 201, resp.text

                current["owner"] = "other-user"
                assert client.post("/api/integrations/", json=_S3_DESTINATION).status_code == 201
                blocked = client.post("/api/integrations/", json=dict(_S3_DESTINATION, name="Second"))
                assert blocked.status_code == 403
        finally:
            app.dependency_overrides.clear()

    def test_create_destination_allowed_under_limit(self, int_engine, int_session):
        """Users under the destination quota can create integrations."""
        _make_profile(int_session, tier="professional")
        _make_plan(int_session, tier="professional", max_storage_destinations=5, max_mailboxes=3)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                resp = client.post("/api/integrations/", json=_S3_DESTINATION)
                assert resp.status_code == 201
        finally:
            app.dependency_overrides.clear()

    def test_free_tier_allows_one_destination(self, int_engine, int_session):
        """Free tier allows exactly 1 destination."""
        _make_profile(int_session, tier="free")
        _make_plan(int_session, tier="free", max_storage_destinations=1, max_mailboxes=0)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                resp1 = client.post("/api/integrations/", json=_S3_DESTINATION)
                assert resp1.status_code == 201

                second = dict(_S3_DESTINATION, name="Second")
                resp2 = client.post("/api/integrations/", json=second)
                assert resp2.status_code == 403
        finally:
            app.dependency_overrides.clear()


@pytest.mark.integration
class TestQuotaEnforcementSources:
    """Tests for IMAP source quota enforcement on POST /api/integrations/."""

    def test_create_imap_source_blocked_on_free_tier(self, int_engine, int_session):
        """Free-tier users cannot add IMAP source integrations."""
        _make_profile(int_session, tier="free")
        _make_plan(int_session, tier="free", max_storage_destinations=1, max_mailboxes=0)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                resp = client.post("/api/integrations/", json=_IMAP_SOURCE)
                assert resp.status_code == 403
                assert "plan" in resp.json()["detail"].lower()
        finally:
            app.dependency_overrides.clear()

    def test_create_imap_source_blocked_at_limit(self, int_engine, int_session):
        """Starter-tier users with 1 IMAP source cannot add a second."""
        _make_profile(int_session, tier="starter")
        _make_plan(int_session, tier="starter", max_storage_destinations=2, max_mailboxes=1)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                resp1 = client.post("/api/integrations/", json=_IMAP_SOURCE)
                assert resp1.status_code == 201

                second = dict(_IMAP_SOURCE, name="Second Mailbox")
                resp2 = client.post("/api/integrations/", json=second)
                assert resp2.status_code == 403
        finally:
            app.dependency_overrides.clear()

    def test_create_imap_source_unlimited_on_power_tier(self, int_engine, int_session):
        """Power-tier users can add multiple IMAP sources (unlimited)."""
        _make_profile(int_session, tier="business")
        _make_plan(int_session, tier="business", max_storage_destinations=10, max_mailboxes=0)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                resp1 = client.post("/api/integrations/", json=_IMAP_SOURCE)
                resp2 = client.post("/api/integrations/", json=dict(_IMAP_SOURCE, name="Second"))
                resp3 = client.post("/api/integrations/", json=dict(_IMAP_SOURCE, name="Third"))
            assert resp1.status_code == 201
            assert resp2.status_code == 201
            assert resp3.status_code == 201
        finally:
            app.dependency_overrides.clear()

    def test_watch_folder_source_not_quota_limited(self, int_engine, int_session):
        """WATCH_FOLDER sources are not subject to mailbox quota limits."""
        _make_profile(int_session, tier="free")
        _make_plan(int_session, tier="free", max_storage_destinations=1, max_mailboxes=0)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                payload = {
                    "direction": "SOURCE",
                    "integration_type": "WATCH_FOLDER",
                    "name": "My Folder",
                    "config": {"path": "/tmp/watch"},
                    "is_active": True,
                }
                resp = client.post("/api/integrations/", json=payload)
                assert resp.status_code == 201
        finally:
            app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Quota helpers unit tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestQuotaHelpers:
    """Unit tests for the quota helper functions."""

    def test_get_max_destinations_free_tier(self):
        from app.api.integrations import _get_max_destinations

        assert _get_max_destinations({"id": "free", "max_storage_destinations": 1}) == 1

    def test_get_max_destinations_paid_explicit(self):
        from app.api.integrations import _get_max_destinations

        assert _get_max_destinations({"id": "starter", "max_storage_destinations": 2}) == 2

    def test_get_max_destinations_paid_unlimited(self):
        from app.api.integrations import _get_max_destinations

        assert _get_max_destinations({"id": "business", "max_storage_destinations": 0}) is None

    def test_get_max_sources_free_tier(self):
        from app.api.integrations import _get_max_sources

        assert _get_max_sources({"id": "free", "max_mailboxes": 0}) == 0

    def test_get_max_sources_paid_explicit(self):
        from app.api.integrations import _get_max_sources

        assert _get_max_sources({"id": "starter", "max_mailboxes": 1}) == 1

    def test_get_max_sources_paid_unlimited(self):
        from app.api.integrations import _get_max_sources

        assert _get_max_sources({"id": "business", "max_mailboxes": 0}) is None


# ---------------------------------------------------------------------------
# Connection test endpoint tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestWatchFolderConnections:
    """Test both paths through the Watch Folder dispatcher without contacting a provider."""

    _watch = {"integration_type": "WATCH_FOLDER", "direction": "SOURCE", "name": "Receipts"}
    _dropbox = {"source_type": "dropbox", "folder_path": "/Receipts"}
    _grant = {"app_key": "test-key", "app_secret": "app-secret", "refresh_token": "private-token"}

    def test_dropbox_account_then_folder(self, int_client: TestClient) -> None:
        """A missing selection probes the account, while the root is an explicit folder."""
        with unittest.mock.patch("dropbox.Dropbox") as sdk:
            payload = {**self._watch, "config": {"source_type": "dropbox"}, "credentials": self._grant}
            response = int_client.post("/api/integrations/test", json=payload)
            assert response.json()["code"] == "account_ok"
            assert "Dropbox account" in response.json()["message"]
            sdk.return_value.users_get_current_account.assert_called_once_with()
            sdk.return_value.files_list_folder.assert_not_called()
            payload["config"] = {**self._dropbox, "folder_path": "/"}
            assert int_client.post("/api/integrations/test", json=payload).json()["code"] == "folder_ok"
            sdk.return_value.files_list_folder.assert_called_once_with("", limit=1)

    def test_dropbox_saved_operator_grant(self, int_client: TestClient, int_session: Session) -> None:
        """Use the operator app only when explicitly enabled. Never disclose or replace the stored grant."""
        from app.config import settings

        grant = {"auth_mode": "operator", "refresh_token": "private-token"}
        created = int_client.post(
            "/api/integrations/", json={**self._watch, "config": self._dropbox, "credentials": grant}
        )
        integration_id = created.json()["id"]
        record = int_session.get(UserIntegration, integration_id)
        assert record and record.credentials.startswith("enc:")
        url = f"/api/integrations/{integration_id}/test"
        with (
            unittest.mock.patch.object(settings, "dropbox_allow_global_credentials_for_integrations", False),
            unittest.mock.patch.object(settings, "dropbox_app_key", "test-key"),
            unittest.mock.patch.object(settings, "dropbox_app_secret", "app-secret"),
            unittest.mock.patch("dropbox.Dropbox") as sdk,
        ):
            assert int_client.post(url).json()["code"] == "incomplete"
            sdk.assert_not_called()
            settings.dropbox_allow_global_credentials_for_integrations = True
            result = int_client.post(url)
            assert result.json()["success"] is True
            assert result.json()["message"] == "Dropbox folder is accessible."
            assert "private-token" not in result.text and "app-secret" not in result.text
            assert sdk.call_args.kwargs["oauth2_refresh_token"] == grant["refresh_token"]
            assert sdk.call_args.kwargs["app_secret"] == "app-secret"
            sdk.return_value.files_list_folder.assert_called_once_with("/Receipts", limit=1)
            int_session.refresh(record)
            assert record.last_error is None and record.last_used_at is not None
            assert json.loads(decrypt_value(record.credentials)) == grant

    def test_saved_failure_is_sanitized(self, int_client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
        """Save only safe error text even when the SDK includes the grant in an exception."""
        from dropbox.exceptions import ApiError, AuthError

        payload = {**self._watch, "config": self._dropbox, "credentials": self._grant}
        saved = int_client.post("/api/integrations/", json=payload).json()
        url = f"/api/integrations/{saved['id']}"
        path_error = unittest.mock.Mock()
        path_error.is_path.return_value = True
        failures = [
            (AuthError("private-token", unittest.mock.Mock()), "not_authorized"),
            (ApiError("private-token", path_error, None, None), "invalid_folder"),
            (TimeoutError("private-token"), "unreachable"),
        ]
        with unittest.mock.patch("dropbox.Dropbox") as sdk:
            for error, code in failures:
                sdk.return_value.files_list_folder.side_effect = error
                result = int_client.post(f"{url}/test")
                assert result.json()["success"] is False
                assert result.json()["code"] == code
                assert "private-token" not in result.text
                assert int_client.get(url).json()["last_error"] == result.json()["message"]
        assert "private-token" not in caplog.text

    @pytest.mark.parametrize(
        "source, name", [("dropbox", "Dropbox"), ("google_drive", "Google Drive"), ("onedrive", "OneDrive")]
    )
    def test_oauth_source_prompts_to_connect(self, int_client: TestClient, source: str, name: str) -> None:
        """Both saved and provisional sources need a personal grant."""
        payload = {**self._watch, "config": {"source_type": source}}
        saved = int_client.post("/api/integrations/", json=payload).json()
        for result in (
            int_client.post("/api/integrations/test", json=payload),
            int_client.post(f"/api/integrations/{saved['id']}/test"),
        ):
            assert result.json()["success"] is False
            assert result.json()["code"] == "not_authorized"
            assert f"Connect {name}" in result.json()["message"]

    def test_edit_probes_only_the_proposed_folder(self, int_client: TestClient) -> None:
        """A trial must neither change the saved settings nor reroute the account."""
        payload = {**self._watch, "config": self._dropbox, "credentials": self._grant}
        saved = int_client.post("/api/integrations/", json=payload).json()
        trial = {**self._watch, "integration_id": saved["id"], "config": {**self._dropbox, "folder_path": "/Other"}}
        with unittest.mock.patch("dropbox.Dropbox") as sdk:
            assert int_client.post("/api/integrations/test", json=trial).json()["code"] == "folder_ok"
            sdk.return_value.files_list_folder.assert_called_once_with("/Other", limit=1)
        assert int_client.get(f"/api/integrations/{saved['id']}").json() == saved
        dav = {"source_type": "webdav", "url": "https://cloud.example.com"}
        payload = {**self._watch, "config": dav, "credentials": {"username": "user", "password": "private-token"}}
        trial["integration_id"] = int_client.post("/api/integrations/", json=payload).json()["id"]
        trial["config"] = {**dav, "url": "https://another.example.com"}
        with unittest.mock.patch("requests.request") as request:
            assert int_client.post("/api/integrations/test", json=trial).json()["code"] == "save_first"
            request.assert_not_called()

    def test_cannot_test_another_owners_grant(self, int_client: TestClient, int_session: Session) -> None:
        """Neither the card nor the edit form may access a different user's integration."""
        other = UserIntegration(owner_id=_OTHER_OWNER, **self._watch, config=json.dumps(self._dropbox))
        int_session.add(other)
        int_session.commit()
        with unittest.mock.patch("app.api.integrations._decode_credentials") as decode:
            assert int_client.post(f"/api/integrations/{other.id}/test").status_code == 404
            trial = {**self._watch, "integration_id": other.id, "config": self._dropbox}
            assert int_client.post("/api/integrations/test", json=trial).status_code == 404
            decode.assert_not_called()

    def test_google_checks_folder_metadata(self, int_client: TestClient) -> None:
        """Refresh a user grant, reject files and trashed folders, and check service-account token destinations."""
        from app.config import settings

        config = {"source_type": "google_drive", "folder_id": "drive-folder"}
        payload = {**self._watch, "config": config, "credentials": {"refresh_token": "private-token"}}
        with (
            unittest.mock.patch.object(settings, "google_drive_client_id", "client"),
            unittest.mock.patch.object(settings, "google_drive_client_secret", "app-secret"),
            unittest.mock.patch("google.oauth2.credentials.Credentials") as oauth,
            unittest.mock.patch("google.oauth2.service_account.Credentials.from_service_account_info") as account,
            unittest.mock.patch("googleapiclient.discovery.build") as build,
        ):
            get = build.return_value.files.return_value.get
            folder = {"mimeType": "application/vnd.google-apps.folder"}
            get.return_value.execute.return_value = folder
            assert int_client.post("/api/integrations/test", json=payload).json()["code"] == "folder_ok"
            oauth.return_value.refresh.assert_called_once()
            assert get.call_args.kwargs["fileId"] == "drive-folder"
            for item in ({"mimeType": "application/pdf"}, {**folder, "trashed": True}):
                get.return_value.execute.return_value = item
                assert int_client.post("/api/integrations/test", json=payload).json()["code"] == "invalid_folder"
            info = {"client_email": "test@example.com", "private_key": "fake-key", "token_uri": "http://127.0.0.1"}
            payload["credentials"] = {"credentials_json": json.dumps(info)}
            assert int_client.post("/api/integrations/test", json=payload).json()["code"] == "incomplete"
            account.assert_not_called()
            info["token_uri"] = "https://oauth2.googleapis.com/token"
            payload["credentials"] = {"credentials_json": json.dumps(info)}
            get.return_value.execute.return_value = folder
            assert int_client.post("/api/integrations/test", json=payload).json()["code"] == "folder_ok"
            account.assert_called_once()

    def test_onedrive_checks_selected_folder(self, int_client: TestClient) -> None:
        """Use only the user's credentials and an encoded path on the Microsoft Graph host."""
        config = {"source_type": "onedrive", "folder_path": "/Scans & receipts"}
        grant = {"client_id": "client", "client_secret": "app-secret", "refresh_token": "private-token"}
        payload = {**self._watch, "config": config, "credentials": grant}
        with unittest.mock.patch("requests.post") as token, unittest.mock.patch("requests.get") as graph:
            token.return_value.status_code = 400
            assert int_client.post("/api/integrations/test", json=payload).json()["code"] == "not_authorized"
            graph.assert_not_called()
            token.return_value.status_code = 200
            token.return_value.json.return_value = {"access_token": "access-secret"}
            graph.return_value.status_code = 200
            graph.return_value.json.return_value = {"folder": {}}
            result = int_client.post("/api/integrations/test", json=payload)
            assert result.json()["code"] == "folder_ok"
            assert "access-secret" not in result.text
            assert graph.call_args.args[0] == "https://graph.microsoft.com/v1.0/me/drive/root:/Scans%20%26%20receipts"
            assert graph.call_args.kwargs["allow_redirects"] is False
            graph.return_value.status_code = 404
            assert int_client.post("/api/integrations/test", json=payload).json()["code"] == "invalid_folder"

    def test_local_checks_only_path_format_and_rejects_unknown_sources(self, int_client: TestClient) -> None:
        """Never expose server directory contents or dispatch to unrelated destination testers."""
        for path in ("relative", "/data/../etc", "//host/share", "/folder\x00name", "/"):
            payload = {**self._watch, "config": {"source_type": "local", "folder_path": path}}
            result = int_client.post("/api/integrations/test", json=payload).json()
            assert result["success"] is False and result["code"] == "local_invalid"
        payload = {**self._watch, "config": {"folder_path": "/worker/inbox"}}
        result = int_client.post("/api/integrations/test", json=payload).json()
        assert result["success"] is True and "worker" in result["message"]
        payload["config"] = {"source_type": "vector_database"}
        saved = int_client.post("/api/integrations/", json=payload).json()
        assert int_client.post(f"/api/integrations/{saved['id']}/test").json()["code"] == "unknown_source"


@pytest.mark.integration
class TestWatchFolderRemoteConnections:
    """Read-only connection probes for Watch Folder sources with user-supplied hosts."""

    _login = {"username": "reader", "password": "watch-secret"}
    _keys = {"access_key_id": "test-key", "secret_access_key": "watch-secret"}

    @staticmethod
    def _probe(client: TestClient, config: dict[str, str], credentials: dict[str, str]) -> str:
        payload = {"integration_type": "WATCH_FOLDER", "config": config, "credentials": credentials}
        response = client.post("/api/integrations/test", json=payload)
        assert response.status_code == 200
        assert "watch-secret" not in response.text
        result = response.json()
        assert result["success"] is (result["code"] in {"folder_ok", "bucket_ok"})
        assert config["source_type"] in result["message"].lower()
        return result["code"]

    def test_s3_checks_prefix_with_explicit_credentials(self, int_client: TestClient) -> None:
        """Check list access even when the prefix is empty, without fetching documents."""
        from botocore.exceptions import ClientError

        config = {"source_type": "s3", "bucket": "inbox", "prefix": "scans/", "endpoint_url": "https://s3.example.com"}
        with unittest.mock.patch("boto3.client") as client:
            listing = client.return_value.list_objects_v2
            listing.return_value = {"KeyCount": 0}
            assert self._probe(int_client, config, self._keys) == "bucket_ok"
            assert client.call_args.kwargs["aws_access_key_id"] == self._keys["access_key_id"]
            assert client.call_args.kwargs["aws_secret_access_key"] == self._keys["secret_access_key"]
            assert client.call_args.kwargs["endpoint_url"] == config["endpoint_url"]
            listing.assert_called_once_with(Bucket="inbox", Prefix="scans/", MaxKeys=1)
            for error, code in [("NoSuchBucket", "invalid_bucket"), ("AccessDenied", "not_authorized")]:
                listing.side_effect = ClientError(
                    {"Error": {"Code": error, "Message": "watch-secret"}}, "ListObjectsV2"
                )
                assert self._probe(int_client, config, self._keys) == code

    def test_s3_requires_bucket_and_never_uses_ambient_credentials(self, int_client: TestClient) -> None:
        """Incomplete S3 requests must not create an SDK client."""
        with unittest.mock.patch("boto3.client") as client:
            assert self._probe(int_client, {"source_type": "s3"}, self._keys) == "incomplete"
            assert self._probe(int_client, {"source_type": "s3", "bucket": "inbox"}, {}) == "not_authorized"
            client.assert_not_called()

    @pytest.mark.parametrize("provider", ["webdav", "nextcloud"])
    def test_dav_checks_the_selected_collection(self, int_client: TestClient, provider: str) -> None:
        """Probe only the target directory and never follow a redirect with credentials."""
        config = {"source_type": provider, "url": "https://cloud.example.com/dav/", "folder_path": "/Inbox"}
        with unittest.mock.patch("requests.request") as request:
            response = request.return_value
            response.status_code = 207
            response.content = (
                b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>/dav/Inbox/</d:href><d:propstat>'
                b"<d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>"
                b"<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"
            )
            assert self._probe(int_client, config, self._login) == "folder_ok"
            assert request.call_args.args == ("PROPFIND", "https://cloud.example.com/dav/Inbox/")
            assert request.call_args.kwargs["headers"]["Depth"] == "0"
            assert request.call_args.kwargs["allow_redirects"] is False
            collection = response.content
            response.content = collection.replace(b"200 OK", b"403 Forbidden")
            assert self._probe(int_client, config, self._login) == "not_authorized"
            response.content = collection.replace(b"<d:collection/>", b"")
            assert self._probe(int_client, config, self._login) == "invalid_folder"
            for status, code in [
                (302, "unreachable"),
                (401, "not_authorized"),
                (404, "invalid_folder"),
                (503, "unreachable"),
            ]:
                response.status_code = status
                assert self._probe(int_client, config, self._login) == code

    def test_ftp_authenticates_and_changes_directory(self, int_client: TestClient) -> None:
        """A missing FTP folder must be distinguished from a failed login."""
        from ftplib import error_perm

        config = {"source_type": "ftp", "host": "ftp.example.com", "folder_path": "/Inbox"}
        with unittest.mock.patch("ftplib.FTP_TLS") as tls, unittest.mock.patch("ftplib.FTP") as plain:
            ftp = tls.return_value
            assert self._probe(int_client, config, self._login) == "folder_ok"
            ftp.login.assert_called_once()
            ftp.cwd.assert_called_once_with("/Inbox")
            ftp.cwd.side_effect = error_perm("550 No such folder")  # noqa: S321 - mocked exception only
            assert self._probe(int_client, config, self._login) == "invalid_folder"
            ftp.login.side_effect = error_perm("530 watch-secret")  # noqa: S321 - mocked exception only
            assert self._probe(int_client, config, self._login) == "not_authorized"
            assert ftp.close.call_count == 3
            plain.assert_not_called()

    def test_sftp_uses_only_supplied_credentials(self, int_client: TestClient) -> None:
        """Do not try the server's own agent or local keys against a user-supplied host."""
        config = {"source_type": "sftp", "host": "sftp.example.com", "folder_path": "/Inbox", "username": "reader"}
        with unittest.mock.patch("paramiko.SSHClient") as ssh_client:
            ssh = ssh_client.return_value
            sftp = ssh.open_sftp.return_value
            assert self._probe(int_client, config, {"password": "watch-secret"}) == "folder_ok"
            assert ssh.connect.call_args.kwargs["allow_agent"] is False
            assert ssh.connect.call_args.kwargs["look_for_keys"] is False
            sftp.chdir.assert_called_once_with("/Inbox")
            sftp.close.assert_called_once()
            ssh.close.assert_called_once()
            sftp.chdir.side_effect = FileNotFoundError("missing")
            assert self._probe(int_client, config, self._login) == "invalid_folder"
            ssh.connect.side_effect = TimeoutError("watch-secret")
            assert self._probe(int_client, config, self._login) == "unreachable"

    @pytest.mark.parametrize(
        ("config", "client"),
        [
            ({"source_type": "s3", "endpoint_url": "https://127.0.0.1", "bucket": "inbox"}, "boto3.client"),
            ({"source_type": "webdav", "url": "http://169.254.169.254/"}, "requests.request"),
            ({"source_type": "nextcloud", "url": "https://10.0.0.10/"}, "requests.request"),
            ({"source_type": "ftp", "host": "127.0.0.1"}, "ftplib.FTP_TLS"),
            ({"source_type": "sftp", "host": "::1"}, "paramiko.SSHClient"),
        ],
    )
    def test_private_host_blocked_on_test_and_save(
        self, int_client: TestClient, config: dict[str, str], client: str
    ) -> None:
        """Reject private network targets before opening a provider connection."""
        config = {**config, "folder_path": "/Inbox"}
        credentials = self._keys if config["source_type"] == "s3" else self._login
        with unittest.mock.patch(client) as connect:
            assert self._probe(int_client, config, credentials) == "blocked_host"
            payload = {"direction": "SOURCE", "name": "Inbox", "integration_type": "WATCH_FOLDER", "config": config}
            assert int_client.post("/api/integrations/", json=payload).status_code == 422
            connect.assert_not_called()

    def test_saved_host_is_checked_again(self, int_client: TestClient) -> None:
        """A hostname that now resolves privately must not receive the stored password."""
        payload = {
            "direction": "SOURCE",
            "integration_type": "WATCH_FOLDER",
            "name": "Inbox",
            "config": {"source_type": "webdav", "url": "https://cloud.example.com/", "folder_path": "/Inbox"},
            "credentials": self._login,
        }
        created = int_client.post("/api/integrations/", json=payload)
        assert created.status_code == 201
        with (
            unittest.mock.patch("app.utils.network.is_private_ip", return_value=True),
            unittest.mock.patch("requests.request") as request,
        ):
            result = int_client.post(f"/api/integrations/{created.json()['id']}/test")
            assert result.json()["code"] == "blocked_host"
            request.assert_not_called()


@pytest.mark.integration
class TestConnectionTestEndpoint:
    """Tests for POST /api/integrations/test."""

    def test_test_unsupported_type(self, int_client):
        """Unsupported integration types return a helpful non-error message."""
        payload = {
            "integration_type": "RCLONE",
            "config": {},
            "credentials": {"username": "user", "password": "pass"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "not yet supported" in data["message"]

    @pytest.mark.parametrize(
        ("status", "headers", "success", "text"),
        [
            (200, {"x-version": "3.6.3"}, True, "Paperless-ngx 3.6.3"),
            (401, {}, False, "refused the token"),
            (301, {"location": "https://paperless.example.com/"}, False, "another address"),
            (200, {}, False, "no Paperless-ngx"),
        ],
    )
    def test_test_paperless(self, int_client, status, headers, success, text):
        """The test reads one document, never writes, and names what is wrong."""
        import httpx

        payload = {
            "integration_type": "PAPERLESS",
            "config": {"url": "https://paperless.example.com/"},
            "credentials": {"api_token": "secret-token"},
        }
        with (
            unittest.mock.patch("app.utils.network.is_private_ip", return_value=False),
            unittest.mock.patch("httpx.get", return_value=httpx.Response(status, headers=headers)) as get,
        ):
            data = int_client.post("/api/integrations/test", json=payload).json()
        assert data["success"] is success
        assert text in data["message"]
        assert get.call_args.args == ("https://paperless.example.com/api/documents/",)
        assert get.call_args.kwargs["headers"] == {"Authorization": "Token secret-token"}
        assert get.call_args.kwargs["follow_redirects"] is False

    @pytest.mark.parametrize("integration_type", ["PAPERLESS", "WEBDAV"])
    def test_test_private_host_needs_the_operators_permission(self, int_client, monkeypatch, integration_type):
        """A private address is contacted only when the operator listed it, as when saving."""
        import httpx

        from app.config import settings

        payload = {
            "integration_type": integration_type,
            "config": {"url": "http://192.168.1.10:8000"},
            "credentials": {"api_token": "t", "username": "u", "password": "p"},
        }
        answer = httpx.Response(200, headers={"x-version": "3.6.3"})
        with (
            unittest.mock.patch("httpx.get", return_value=answer) as get,
            unittest.mock.patch("httpx.request", return_value=answer) as request,
        ):
            monkeypatch.setattr(settings, "integration_allowed_private_hosts", "")
            assert int_client.post("/api/integrations/test", json=payload).json()["success"] is False
            assert not get.called and not request.called
            monkeypatch.setattr(settings, "integration_allowed_private_hosts", "192.168.1.10")
            assert int_client.post("/api/integrations/test", json=payload).json()["success"] is True

    def test_test_dropbox_missing_refresh_token(self, int_client):
        """Dropbox test with missing refresh_token returns failure."""
        payload = {
            "integration_type": "DROPBOX",
            "config": {},
            "credentials": {"app_key": "key", "app_secret": "secret"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "refresh_token" in data["message"].lower()

    def test_test_dropbox_missing_app_key(self, int_client):
        """Dropbox test with missing app_key/app_secret returns failure."""
        payload = {
            "integration_type": "DROPBOX",
            "config": {},
            "credentials": {"refresh_token": "rtoken"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "app_key" in data["message"].lower()

    def test_test_dropbox_invalid_credentials(self, int_client):
        """Dropbox test with bad credentials returns an auth failure."""
        from unittest.mock import MagicMock, patch

        import dropbox.exceptions as dbx_exc

        with patch("app.api.integrations.dbx_lib") as mock_dbx:
            mock_instance = MagicMock()
            mock_dbx.Dropbox.return_value = mock_instance
            mock_instance.users_get_current_account.side_effect = dbx_exc.AuthError("req_id", MagicMock())
            payload = {
                "integration_type": "DROPBOX",
                "config": {},
                "credentials": {
                    "app_key": "bad_key",
                    "app_secret": "bad_secret",
                    "refresh_token": "bad_token",
                },
            }
            resp = int_client.post("/api/integrations/test", json=payload)
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is False
            assert "authentication failed" in data["message"].lower()

    def test_test_dropbox_success(self, int_client):
        """Dropbox test with valid (mocked) credentials returns success."""
        from unittest.mock import MagicMock, patch

        with patch("app.api.integrations.dbx_lib") as mock_dbx:
            mock_instance = MagicMock()
            mock_dbx.Dropbox.return_value = mock_instance
            mock_account = MagicMock()
            mock_account.name.display_name = "Test User"
            mock_instance.users_get_current_account.return_value = mock_account

            payload = {
                "integration_type": "DROPBOX",
                "config": {},
                "credentials": {
                    "app_key": "valid_key",
                    "app_secret": "valid_secret",
                    "refresh_token": "valid_token",
                },
            }
            resp = int_client.post("/api/integrations/test", json=payload)
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is True
            assert "dropbox connection successful" in data["message"].lower()

    def test_test_invalid_type_returns_400(self, int_client):
        """Invalid integration_type returns 400."""
        payload = {
            "integration_type": "INVALID",
            "config": {},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 400

    def test_test_imap_missing_fields(self, int_client):
        """IMAP test with missing fields returns failure."""
        payload = {
            "integration_type": "IMAP",
            "config": {"host": ""},
            "credentials": {},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "Missing" in data["message"]

    def test_test_imap_blocks_private_ip(self, int_client):
        """IMAP test with private IP returns failure (SSRF protection)."""
        payload = {
            "integration_type": "IMAP",
            "config": {
                "host": "127.0.0.1",
                "port": 993,
                "username": "user",
            },
            "credentials": {"password": "pass"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "Invalid hostname or IP address" in data["message"]

    def test_test_s3_missing_bucket(self, int_client):
        """S3 test with missing bucket returns failure."""
        payload = {
            "integration_type": "S3",
            "config": {},
            "credentials": {"access_key_id": "AKIA", "secret_access_key": "secret"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "bucket" in data["message"].lower()

    def test_test_s3_blocks_private_ip(self, int_client):
        """S3 test with private IP endpoint returns failure (SSRF protection)."""
        payload = {
            "integration_type": "S3",
            "config": {"bucket": "my-bucket", "endpoint_url": "http://127.0.0.1:9000"},
            "credentials": {"access_key_id": "AKIA", "secret_access_key": "secret"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "Invalid endpoint URL or private IP" in data["message"]

    def test_test_s3_reaches_a_private_endpoint_the_operator_allowed(self, int_client, monkeypatch):
        """INTEGRATION_ALLOWED_PRIVATE_HOSTS counts for the test as it does for the delivery."""
        from app.config import settings

        monkeypatch.setattr(settings, "integration_allowed_private_hosts", "127.0.0.1")
        payload = {
            "integration_type": "S3",
            "config": {"bucket": "my-bucket", "endpoint_url": "http://127.0.0.1:9000"},
            "credentials": {"access_key_id": "AKIA", "secret_access_key": "secret"},
        }
        with unittest.mock.patch("boto3.client") as client:
            resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.json()["success"] is True
        client.return_value.head_bucket.assert_called_once_with(Bucket="my-bucket")

    def test_test_webdav_missing_url(self, int_client):
        """WebDAV test with missing URL returns failure."""
        payload = {
            "integration_type": "WEBDAV",
            "config": {},
            "credentials": {"username": "u", "password": "p"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "url" in data["message"].lower()

    def test_test_webdav_blocks_private_ip(self, int_client):
        """WebDAV test blocks requests to private/internal IPs (SSRF protection)."""
        payload = {
            "integration_type": "WEBDAV",
            "config": {"url": "http://127.0.0.1/webdav"},
            "credentials": {"username": "u", "password": "p"},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "internal" in data["message"].lower() or "private" in data["message"].lower()

    def test_test_webdav_blocks_localhost(self, int_client):
        """WebDAV test blocks requests to localhost."""
        payload = {
            "integration_type": "WEBDAV",
            "config": {"url": "http://localhost/webdav"},
            "credentials": {},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "internal" in data["message"].lower() or "private" in data["message"].lower()

    def test_test_webdav_blocks_file_scheme(self, int_client):
        """WebDAV test blocks file:// scheme."""
        payload = {
            "integration_type": "WEBDAV",
            "config": {"url": "file:///etc/passwd"},
            "credentials": {},
        }
        resp = int_client.post("/api/integrations/test", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "scheme" in data["message"].lower()

    @unittest.mock.patch("httpx.request")
    def test_test_webdav_success(self, mock_request, int_client):
        """WebDAV test succeeds with valid credentials and a valid status code."""
        mock_response = unittest.mock.MagicMock()
        mock_response.status_code = 207  # Typical WebDAV success for PROPFIND
        mock_request.return_value = mock_response

        payload = {
            "integration_type": "WEBDAV",
            "config": {"url": "https://example.com/webdav"},
            "credentials": {"username": "user1", "password": "password123"},
        }
        with unittest.mock.patch("app.utils.network.is_private_ip", return_value=False):
            resp = int_client.post("/api/integrations/test", json=payload)

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True

        mock_request.assert_called_once_with(
            "PROPFIND",
            "https://example.com/webdav",
            auth=("user1", "password123"),
            headers={"Depth": "0"},
            timeout=10.0,
            follow_redirects=False,
        )

    @unittest.mock.patch("httpx.request")
    def test_test_webdav_failure_status(self, mock_request, int_client):
        """WebDAV test fails if the server returns a 4xx or 5xx status code."""
        mock_response = unittest.mock.MagicMock()
        mock_response.status_code = 401
        mock_request.return_value = mock_response

        payload = {
            "integration_type": "WEBDAV",
            "config": {"url": "https://example.com/webdav"},
            "credentials": {"username": "user1", "password": "wrong"},
        }
        with unittest.mock.patch("app.utils.network.is_private_ip", return_value=False):
            resp = int_client.post("/api/integrations/test", json=payload)

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "401" in data["message"]

    @unittest.mock.patch("httpx.request")
    def test_test_webdav_exception(self, mock_request, int_client):
        """WebDAV test fails gracefully if an exception occurs during the request."""
        mock_request.side_effect = Exception("Connection error")

        payload = {
            "integration_type": "WEBDAV",
            "config": {"url": "https://example.com/webdav"},
            "credentials": {},
        }
        with unittest.mock.patch("app.utils.network.is_private_ip", return_value=False):
            resp = int_client.post("/api/integrations/test", json=payload)

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "failed" in data["message"].lower()


# ---------------------------------------------------------------------------
# Quota endpoint tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestGoogleDriveConnectionTester:
    def test_service_account_credentials_are_supported(self):
        from app.api.integrations import _test_google_drive_connection

        service = unittest.mock.MagicMock()
        service.about.return_value.get.return_value.execute.return_value = {
            "user": {"emailAddress": "service@example.com"}
        }
        with (
            unittest.mock.patch("google.oauth2.service_account.Credentials.from_service_account_info") as from_info,
            unittest.mock.patch("googleapiclient.discovery.build", return_value=service),
        ):
            result = _test_google_drive_connection(
                {},
                {"credentials_json": json.dumps({"type": "service_account", "client_email": "service@example.com"})},
            )

        assert result["success"] is True
        from_info.assert_called_once()


# ---------------------------------------------------------------------------
# Quota endpoint tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestQuotaEndpoint:
    """Tests for GET /api/integrations/quota/."""

    def test_quota_returns_tier_info(self, int_client):
        """Quota endpoint returns tier information and counts."""
        resp = int_client.get("/api/integrations/quota/")
        assert resp.status_code == 200
        data = resp.json()
        assert "tier_id" in data
        assert "tier_name" in data
        assert "destinations" in data
        assert "sources" in data
        assert "current_count" in data["destinations"]
        assert "max_allowed" in data["destinations"]
        assert "can_add" in data["destinations"]

    def test_quota_reflects_created_integrations(self, int_client):
        """Quota counts update after creating integrations."""
        int_client.post("/api/integrations/", json=_S3_DESTINATION)
        resp = int_client.get("/api/integrations/quota/")
        data = resp.json()
        assert data["destinations"]["current_count"] == 1

    def test_quota_free_tier(self, int_engine, int_session):
        """Free tier shows correct quota limits."""
        _make_profile(int_session, tier="free")
        _make_plan(int_session, tier="free", max_storage_destinations=1, max_mailboxes=0)

        from app.api.integrations import _get_owner_id
        from app.main import app

        def override_db():
            Session = sessionmaker(bind=int_engine)
            session = Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: _OWNER

        try:
            with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
                resp = client.get("/api/integrations/quota/")
                data = resp.json()
                assert data["tier_id"] == "free"
                assert data["destinations"]["max_allowed"] == 1
                assert data["destinations"]["can_add"] is True
                assert data["sources"]["max_allowed"] == 0
                assert data["sources"]["can_add"] is False
        finally:
            app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Folder templates (#1599)
# ---------------------------------------------------------------------------


class TestFolderTemplateValidation:
    """Unknown placeholders are refused when a destination is saved, never at upload time."""

    def test_known_placeholder_is_saved(self, int_client: TestClient) -> None:
        """A destination with {Eingangsjahr} is stored as written."""
        body = {**_S3_DESTINATION, "config": {**_S3_DESTINATION["config"], "folder_prefix": "in/{Eingangsjahr}ff"}}
        resp = int_client.post("/api/integrations/", json=body)
        assert resp.status_code == 201
        assert resp.json()["config"]["folder_prefix"] == "in/{Eingangsjahr}ff"

    def test_unknown_placeholder_is_refused_on_create_and_update(self, int_client: TestClient) -> None:
        """{Person} is not supported yet: 400 with a plain message on create and on update."""
        body = {**_S3_DESTINATION, "config": {**_S3_DESTINATION["config"], "folder_prefix": "in/{Person}"}}
        resp = int_client.post("/api/integrations/", json=body)
        assert resp.status_code == 400
        assert "Person" in resp.json()["detail"] and "{Eingangsjahr}" in resp.json()["detail"]

        created = int_client.post("/api/integrations/", json=_S3_DESTINATION).json()
        resp = int_client.put(
            f"/api/integrations/{created['id']}",
            json={"config": {**_S3_DESTINATION["config"], "folder_prefix": "in/{Person}"}},
        )
        assert resp.status_code == 400


@pytest.mark.integration
class TestAgentSidecarSwitch:
    """Companion files (#1578): on for new folder destinations, a dry-run backfill per destination."""

    def _create(self, client, config):
        payload = {"direction": "DESTINATION", "integration_type": "WEBDAV", "name": "Dav", "config": config}
        return client.post("/api/integrations/", json=payload)

    def test_new_folder_destination_has_switch_on(self, int_client):
        created = self._create(int_client, {"url": "https://dav.example.com", "folder": "Docs"})
        assert created.status_code == 201
        assert created.json()["config"]["agent_sidecar"] is True

    def test_explicit_off_is_kept(self, int_client):
        created = self._create(int_client, {"url": "https://dav.example.com", "agent_sidecar": False})
        assert created.json()["config"]["agent_sidecar"] is False

    def test_email_destination_gets_no_switch(self, int_client):
        payload = {
            "direction": "DESTINATION",
            "integration_type": "EMAIL",
            "name": "Mail",
            "config": {"recipient": "a@example.com"},
        }
        created = int_client.post("/api/integrations/", json=payload)
        assert "agent_sidecar" not in (created.json()["config"] or {})

    def test_backfill_dry_run_then_apply(self, int_client, int_session):
        from datetime import datetime, timezone

        from app.models import FileProcessingStep, FileRecord

        integration_id = self._create(int_client, {"url": "https://dav.example.com"}).json()["id"]
        record = FileRecord(
            owner_id=_OWNER,
            filehash="h1",
            local_filename="/tmp/a.pdf",
            file_size=1,
            created_at=datetime.now(timezone.utc),
        )
        int_session.add(record)
        int_session.commit()
        int_session.add(
            FileProcessingStep(
                file_id=record.id, step_name=f"upload_to_user_integration_{integration_id}", status="success"
            )
        )
        int_session.commit()

        dry = int_client.post(f"/api/integrations/{integration_id}/sidecar-backfill", json={"days": 90})
        assert dry.status_code == 200
        assert dry.json()["documents"] == 1
        assert dry.json()["queued"] == 0
        with unittest.mock.patch("app.tasks.agent_sidecar.backfill_agent_sidecars.delay") as delay:
            applied = int_client.post(
                f"/api/integrations/{integration_id}/sidecar-backfill", json={"days": 90, "apply": True}
            )
        assert applied.json()["queued"] == 1
        delay.assert_called_once_with(integration_id, [record.id])

    def test_backfill_needs_switch_on(self, int_client):
        integration_id = self._create(int_client, {"url": "https://dav.example.com", "agent_sidecar": False}).json()[
            "id"
        ]
        response = int_client.post(f"/api/integrations/{integration_id}/sidecar-backfill", json={})
        assert response.status_code == 409

    def test_backfill_of_other_users_destination_is_404(self, int_client, int_session):
        other = UserIntegration(
            owner_id=_OTHER_OWNER,
            direction="DESTINATION",
            integration_type="WEBDAV",
            name="Theirs",
            config=json.dumps({"url": "https://dav.example.com", "agent_sidecar": True}),
            is_active=True,
        )
        int_session.add(other)
        int_session.commit()
        response = int_client.post(f"/api/integrations/{other.id}/sidecar-backfill", json={"apply": True})
        assert response.status_code == 404
