"""Destinations that use someone else's cloud account (#1596)."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import TribeMembership, UserIntegration, UserProfile
from app.utils.borrowed_credentials import changed_location_keys, is_location_key
from app.utils.encryption import encrypt_value
from tests.test_api_integrations import _make_client, int_engine, int_session  # noqa: F401

pytestmark = pytest.mark.usefixtures("public_hosts")

MEMBER = "julia"
ADMIN = "christian"
TRIBE = "tribe-familie"


def _borrowed(session: Session, lender: str | None = ADMIN) -> int:
    session.add(UserProfile(user_id=ADMIN, display_name="Christian"))
    session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=ADMIN, role="admin"))
    session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=MEMBER, role="member"))
    row = UserIntegration(
        owner_id=MEMBER,
        direction="DESTINATION",
        integration_type="DROPBOX",
        name="Julia Dropbox",
        config=json.dumps({"folder": "/Julia", "size_policy": "stop"}),
        credentials=encrypt_value(json.dumps({"refresh_token": "lender-token"})),
        is_active=True,
        credentials_owner_id=lender,
    )
    session.add(row)
    session.commit()
    return int(row.id)


@pytest.fixture()
def member_client(int_engine):  # noqa: F811
    yield from _make_client(int_engine, MEMBER)


@pytest.mark.unit
def test_location_keys():
    assert is_location_key("folder") and is_location_key("folder_prefix") and is_location_key("endpoint_url")
    assert is_location_key("recipient_email") and is_location_key("data_source_id")
    assert not is_location_key("size_policy") and not is_location_key("optimize_pdf")
    assert changed_location_keys({"folder": "/a", "size_policy": "stop"}, {"folder": "/a", "size_policy": "link"}) == []
    assert changed_location_keys({"folder": "/a"}, {"folder": "/"}) == ["folder"]
    assert changed_location_keys({"folder": "/a"}, {}) == ["folder"]


@pytest.mark.integration
class TestMember:
    def test_member_cannot_change_the_folder(self, member_client: TestClient, int_session: Session):  # noqa: F811
        integration_id = _borrowed(int_session)
        resp = member_client.put(f"/api/integrations/{integration_id}", json={"config": {"folder": "/"}})
        assert resp.status_code == 403
        int_session.expire_all()
        assert json.loads(int_session.get(UserIntegration, integration_id).config)["folder"] == "/Julia"

    def test_member_cannot_replace_the_credentials(self, member_client: TestClient, int_session: Session):  # noqa: F811
        integration_id = _borrowed(int_session)
        resp = member_client.put(f"/api/integrations/{integration_id}", json={"credentials": {"refresh_token": "x"}})
        assert resp.status_code == 403

    def test_member_may_change_harmless_options(self, member_client: TestClient, int_session: Session):  # noqa: F811
        integration_id = _borrowed(int_session)
        resp = member_client.put(
            f"/api/integrations/{integration_id}",
            json={"name": "Meine Ablage", "is_active": False, "config": {"folder": "/Julia", "size_policy": "link"}},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["name"] == "Meine Ablage" and body["config"]["size_policy"] == "link"

    def test_list_marks_the_destination(self, member_client: TestClient, int_session: Session):  # noqa: F811
        _borrowed(int_session)
        item = member_client.get("/api/integrations/").json()[0]
        assert item["credentials_borrowed"] is True and item["credentials_owner_name"] == "Christian"

    def test_member_cannot_test_with_stored_borrowed_credentials(
        self,
        member_client: TestClient,
        int_session: Session,  # noqa: F811
    ):
        int_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=ADMIN, role="admin"))
        int_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=MEMBER, role="member"))
        row = UserIntegration(
            owner_id=MEMBER,
            direction="SOURCE",
            integration_type="WATCH_FOLDER",
            name="Scans",
            config=json.dumps({"source_type": "dropbox", "folder_path": "/Julia"}),
            credentials=encrypt_value(json.dumps({"refresh_token": "lender-token"})),
            credentials_owner_id=ADMIN,
        )
        int_session.add(row)
        int_session.commit()
        resp = member_client.post(
            "/api/integrations/test",
            json={
                "integration_type": "WATCH_FOLDER",
                "integration_id": row.id,
                "config": {"source_type": "dropbox", "folder_path": "/"},
            },
        )
        assert resp.status_code == 403


@pytest.mark.integration
class TestAdmin:
    def test_member_who_is_tribe_admin_may_change_it(self, member_client: TestClient, int_session: Session):  # noqa: F811
        integration_id = _borrowed(int_session)
        int_session.query(TribeMembership).filter(TribeMembership.user_id == MEMBER).update({"role": "admin"})
        int_session.commit()
        resp = member_client.put(f"/api/integrations/{integration_id}", json={"config": {"folder": "/Julia/Neu"}})
        assert resp.status_code == 200
        assert resp.json()["credentials_borrowed"] is False

    def test_lender_may_change_it(self, int_engine, int_session: Session):  # noqa: F811
        integration_id = _borrowed(int_session)
        int_session.query(UserIntegration).filter(UserIntegration.id == integration_id).update({"owner_id": ADMIN})
        int_session.commit()
        for client in _make_client(int_engine, ADMIN):
            resp = client.put(f"/api/integrations/{integration_id}", json={"config": {"folder": "/Julia/2027"}})
            assert resp.status_code == 200

    def test_own_destination_is_unchanged(self, member_client: TestClient, int_session: Session):  # noqa: F811
        integration_id = _borrowed(int_session, lender=None)
        resp = member_client.put(f"/api/integrations/{integration_id}", json={"config": {"folder": "/"}})
        assert resp.status_code == 200
        assert resp.json()["credentials_borrowed"] is False
