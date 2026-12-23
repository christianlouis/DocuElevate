"""Tribe sources without a fixed user: inbox, sheets for several people or the whole Tribe (#1487)."""

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import (
    DocumentRecipient,
    FileRecord,
    IntegrationDirection,
    SeparatorSheet,
    Tenant,
    Tribe,
    TribeMembership,
    UserIntegration,
)
from app.utils.document_recipients import add_sheet_recipient, delivery_recipients
from app.utils.tribe_inbox import document_scope, pending_admins, tribe_of_source
from app.utils.tribe_scope import ensure_personal_scope

TRIBE = "family"


@pytest.fixture
def family(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=TRIBE, tenant_id="default", name="Familie"))
    db_session.add(Tribe(id="other", tenant_id="default", name="Andere"))
    db_session.flush()
    for user, role in (("christian", "admin"), ("anna", "admin"), ("julia", "member"), ("emma", "member")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=user, role=role))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="other", user_id="christian", role="admin"))
    ensure_personal_scope(db_session, "christian")
    db_session.commit()
    return db_session


def _source(db: Session, owner: str = "christian", scope: str = "tribe", tribe: str = TRIBE) -> int:
    config = {"scope": scope, "tribe_id": tribe} if scope == "tribe" else {}
    row = UserIntegration(
        owner_id=owner,
        direction=IntegrationDirection.SOURCE,
        integration_type="IMAP",
        name="Scanner",
        config=json.dumps(config),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row.id


def _inbox_file(db: Session, owner: str = "christian", **extra) -> FileRecord:
    record = FileRecord(
        filehash="h",
        original_filename="scan.pdf",
        local_filename="scan.pdf",
        file_size=10,
        owner_id=owner,
        tenant_id="default",
        tribe_id=TRIBE,
        tribe_intake=True,
        assignment_pending=True,
        is_private=True,
        **extra,
    )
    db.add(record)
    db.commit()
    return record


def _sheet(db: Session, sheet_id: str, people: list[str] | None = None, audience: str = "person") -> str:
    db.add(
        SeparatorSheet(
            id=sheet_id,
            tenant_id="default",
            tribe_id=TRIBE,
            recipient_id=(people or ["christian"])[0],
            audience=audience,
            recipient_ids=json.dumps(people) if people else None,
            created_by="christian",
        )
    )
    db.commit()
    return sheet_id


@pytest.mark.unit
class TestScope:
    def test_tribe_source_of_an_admin_lands_in_the_inbox(self, family):
        scope = document_scope(family, "christian", _source(family))
        assert scope == {
            "tenant_id": "default",
            "tribe_id": TRIBE,
            "tribe_intake": True,
            "assignment_pending": True,
            "is_private": True,
            "billing_tribe_id": None,
        }

    def test_user_source_keeps_the_personal_scope(self, family):
        scope = document_scope(family, "christian", _source(family, scope="user"))
        assert scope["tribe_id"] != TRIBE and "assignment_pending" not in scope

    def test_owner_no_longer_admin_falls_back(self, family):
        source = _source(family)
        family.query(TribeMembership).filter_by(tribe_id=TRIBE, user_id="christian").update({"role": "member"})
        family.commit()
        assert tribe_of_source(family, source, "christian") is None

    def test_someone_elses_source_is_ignored(self, family):
        assert tribe_of_source(family, _source(family), "julia") is None
        assert tribe_of_source(family, None, "christian") is None


@pytest.mark.unit
class TestSheets:
    def test_sheet_for_several_people_gives_it_to_the_first(self, family):
        record = _inbox_file(family)
        assert add_sheet_recipient(family, record.id, _sheet(family, "s1", ["julia", "emma"]), "christian") == "julia"
        family.commit()
        family.refresh(record)
        assert (record.owner_id, record.is_private, record.assignment_pending) == ("julia", True, False)
        assert delivery_recipients(family, record.id) == ["emma"]

    def test_sheet_for_the_whole_tribe(self, family):
        record = _inbox_file(family)
        add_sheet_recipient(family, record.id, _sheet(family, "s2", audience="tribe"), "christian")
        family.commit()
        family.refresh(record)
        assert (record.owner_id, record.is_private, record.assignment_pending) == ("christian", False, False)
        assert set(delivery_recipients(family, record.id)) == {"anna", "julia", "emma"}

    def test_several_people_on_a_normal_document_only_add_recipients(self, family):
        record = _inbox_file(
            family,
        )
        record.tribe_intake = False
        record.assignment_pending = False
        record.is_private = False
        family.commit()
        add_sheet_recipient(family, record.id, _sheet(family, "s3", ["julia", "emma"]), "christian")
        family.commit()
        family.refresh(record)
        assert record.owner_id == "christian"
        assert {r.user_id for r in family.query(DocumentRecipient).filter_by(file_id=record.id)} == {"julia", "emma"}

    def test_people_who_left_are_skipped(self, family):
        family.query(TribeMembership).filter_by(user_id="julia").delete()
        family.commit()
        record = _inbox_file(family)
        assert add_sheet_recipient(family, record.id, _sheet(family, "s4", ["julia", "emma"]), "christian") == "emma"


@pytest.mark.unit
class TestWaitingDelivery:
    def test_waiting_document_goes_to_the_other_admins(self, family):
        record = _inbox_file(family)
        assert pending_admins(family, record) == ["anna"]
        assert delivery_recipients(family, record.id) == ["anna"]

    def test_assigned_document_no_longer_goes_to_admins(self, family):
        record = _inbox_file(family)
        record.assignment_pending = False
        family.commit()
        assert delivery_recipients(family, record.id) == []


@pytest.mark.integration
class TestInboxApi:
    @pytest.fixture(autouse=True)
    def _as_christian(self, monkeypatch):
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "christian")

    def test_lists_waiting_documents_but_not_split_stacks(self, client: TestClient, family):
        waiting = _inbox_file(family)
        stack = _inbox_file(family)
        _inbox_file(family, split_parent_id=stack.id)
        done = _inbox_file(family)
        done.assignment_pending = False
        family.commit()
        data = client.get(f"/api/tribes/{TRIBE}/inbox").json()
        ids = {item["file_id"] for item in data["items"]}
        assert waiting.id in ids and stack.id not in ids and done.id not in ids
        assert data["total"] == 2 and "julia" in data["members"]

    def test_assign_to_people(self, client: TestClient, family):
        record = _inbox_file(family)
        with patch("app.api.tribe_inbox._deliver_now", return_value=0) as deliver:
            response = client.post(
                f"/api/tribes/{TRIBE}/inbox/{record.id}/assign", json={"user_ids": ["emma", "julia"]}
            )
        assert response.status_code == 200
        family.refresh(record)
        assert (record.owner_id, record.assignment_pending, record.is_private) == ("emma", False, True)
        deliver.assert_called_once()
        assert deliver.call_args.args[1] == ["emma", "julia"]
        assert client.post(f"/api/tribes/{TRIBE}/inbox/{record.id}/assign", json={"everyone": True}).status_code == 404

    def test_assign_to_everyone(self, client: TestClient, family):
        record = _inbox_file(family)
        with patch("app.api.tribe_inbox._deliver_now", return_value=0):
            response = client.post(f"/api/tribes/{TRIBE}/inbox/{record.id}/assign", json={"everyone": True})
        assert response.status_code == 200
        family.refresh(record)
        assert (record.owner_id, record.is_private) == ("christian", False)

    def test_rejects_outsiders_and_non_admins(self, client: TestClient, family, monkeypatch):
        record = _inbox_file(family)
        url = f"/api/tribes/{TRIBE}/inbox/{record.id}/assign"
        assert client.post(url, json={"user_ids": ["stranger"]}).status_code == 400
        assert client.post(url, json={}).status_code == 400
        assert client.post(f"/api/tribes/other/inbox/{record.id}/assign", json={"everyone": True}).status_code == 404
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "julia")
        assert client.get(f"/api/tribes/{TRIBE}/inbox").status_code == 403
        assert client.post(url, json={"user_ids": ["julia"]}).status_code == 403


@pytest.mark.integration
class TestPrintForSeveral:
    @pytest.fixture(autouse=True)
    def _as_christian(self, monkeypatch):
        monkeypatch.setattr("app.api.separator_sheets.get_current_owner_id", lambda request: "christian")

    def test_several_people(self, client: TestClient, family):
        response = client.get(f"/api/separator-sheets.pdf?count=2&recipient={TRIBE}:julia&recipient={TRIBE}:emma")
        assert response.status_code == 200
        sheets = family.query(SeparatorSheet).all()
        assert len(sheets) == 2
        assert {(s.audience, s.recipient_id, s.recipient_ids) for s in sheets} == {
            ("person", "julia", json.dumps(["julia", "emma"]))
        }

    def test_everyone(self, client: TestClient, family):
        assert client.get(f"/api/separator-sheets.pdf?count=1&recipient={TRIBE}:*").status_code == 200
        sheet = family.query(SeparatorSheet).one()
        assert (sheet.audience, sheet.recipient_ids) == ("tribe", None)

    def test_two_tribes_at_once_are_refused(self, client: TestClient, family):
        response = client.get(f"/api/separator-sheets.pdf?count=1&recipient={TRIBE}:julia&recipient=other:christian")
        assert response.status_code == 403
        assert family.query(SeparatorSheet).count() == 0
