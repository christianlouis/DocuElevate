"""Hand your own documents to another member of a shared Tribe."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    DocumentFact,
    DocumentRecipient,
    FileRecord,
    FileShare,
    SharedLink,
    TaxItem,
    Tenant,
    Tribe,
    TribeMembership,
    UserProfile,
)
from app.utils.document_transfer import can_transfer_to, transfer_targets
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id

TRIBE = "family"
URL = "/api/files/owner-transfer"


@pytest.fixture
def family(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=TRIBE, tenant_id="default", name="Familie"))
    db_session.add(Tribe(id="work", tenant_id="default", name="Arbeit"))
    db_session.flush()
    for user, role in (("christian", "admin"), ("julia", "member"), ("emma", "member")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=user, role=role))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="work", user_id="bob", role="admin"))
    db_session.add(UserProfile(user_id="julia", display_name="Julia"))
    ensure_personal_scope(db_session, "christian")
    db_session.commit()
    return db_session


def _doc(db: Session, owner: str = "christian", tribe: str | None = None, **extra) -> FileRecord:
    record = FileRecord(
        filehash="h",
        original_filename="brief.pdf",
        local_filename="brief.pdf",
        file_size=10,
        owner_id=owner,
        tenant_id="default",
        tribe_id=tribe or personal_tribe_id(owner),
        is_private=False,
        ocr_text="Versicherungsnummer A123456789",
        **extra,
    )
    db.add(record)
    db.commit()
    return record


class TestTargets:
    def test_lists_other_members_of_shared_tribes(self, family):
        targets = transfer_targets(family, "christian")
        assert {(t["tribe_id"], t["user_id"]) for t in targets} == {(TRIBE, "julia"), (TRIBE, "emma")}
        assert next(t for t in targets if t["user_id"] == "julia")["name"] == "Julia"
        assert next(t for t in targets if t["user_id"] == "emma")["name"] == "emma"

    def test_no_targets_without_shared_tribe(self, family):
        assert transfer_targets(family, "bob") == []
        assert transfer_targets(family, "nobody") == []

    def test_can_transfer_only_inside_a_common_tribe(self, family):
        assert can_transfer_to(family, "christian", TRIBE, "julia")
        assert not can_transfer_to(family, "christian", TRIBE, "christian")
        assert not can_transfer_to(family, "christian", TRIBE, "bob")
        assert not can_transfer_to(family, "christian", "work", "bob")


@pytest.mark.integration
class TestTransferApi:
    @pytest.fixture(autouse=True)
    def _as_christian(self, monkeypatch):
        monkeypatch.setattr(settings, "multi_user_enabled", True)
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "christian")

    def _post(self, client: TestClient, **body):
        payload = {"user_id": "julia", "tribe_id": TRIBE, **body}
        with patch("app.api.document_transfer.after_commit", return_value=0) as follow_up:
            response = client.post(URL, json=payload)
        return response, follow_up

    def test_targets_endpoint(self, client: TestClient, family):
        data = client.get(f"{URL}/targets").json()
        assert {t["user_id"] for t in data["targets"]} == {"julia", "emma"}

    def test_private_handover_moves_owner_tribe_and_dependents(self, client: TestClient, family):
        record = _doc(family)
        family.add(DocumentFact(file_id=record.id, owner_id="christian", kind="payment", label="Beitrag"))
        family.add(
            TaxItem(file_id=record.id, owner_id="christian", person_owner_id="christian", tax_year=2026, category="x")
        )
        family.add(FileShare(file_id=record.id, owner_id="christian", shared_with_user_id="emma", role="viewer"))
        family.add(SharedLink(token="t" * 32, file_id=record.id, owner_id="christian", is_active=True))
        family.add(DocumentRecipient(file_id=record.id, user_id="julia", tribe_id=TRIBE, reason="sheet"))
        family.commit()

        response, follow_up = self._post(client, file_ids=[record.id])

        assert response.status_code == 200, response.text
        assert response.json()["moved_ids"] == [record.id]
        follow_up.assert_called_once()
        family.expire_all()
        record = family.get(FileRecord, record.id)
        assert (record.owner_id, record.tribe_id, record.is_private) == ("julia", TRIBE, True)
        assert family.query(DocumentFact).filter_by(file_id=record.id).one().owner_id == "julia"
        tax = family.query(TaxItem).filter_by(file_id=record.id).one()
        assert (tax.owner_id, tax.person_owner_id) == ("julia", "julia")
        assert family.query(FileShare).filter_by(file_id=record.id).count() == 0
        assert family.query(SharedLink).filter_by(file_id=record.id).one().is_active is False
        assert family.query(DocumentRecipient).filter_by(file_id=record.id).count() == 0

    def test_tribe_visible_handover_keeps_it_readable(self, client: TestClient, family):
        record = _doc(family)
        response, _ = self._post(client, file_ids=[record.id], visibility="tribe")
        assert response.status_code == 200
        family.expire_all()
        record = family.get(FileRecord, record.id)
        assert (record.owner_id, record.tribe_id, record.is_private) == ("julia", TRIBE, False)

    def test_only_own_documents(self, client: TestClient, family):
        mine = _doc(family)
        hers = _doc(family, owner="emma", tribe=TRIBE)
        response, follow_up = self._post(client, file_ids=[mine.id, hers.id])
        assert response.status_code == 404
        follow_up.assert_not_called()
        family.expire_all()
        assert family.get(FileRecord, mine.id).owner_id == "christian"
        assert family.get(FileRecord, hers.id).owner_id == "emma"
        assert self._post(client, file_ids=[999999])[0].status_code == 404

    def test_tribe_visible_document_of_someone_else_cannot_be_taken(self, client: TestClient, family):
        visible = _doc(family, owner="emma", tribe=TRIBE)
        assert self._post(client, file_ids=[visible.id], user_id="julia")[0].status_code == 404

    def test_target_must_share_the_tribe(self, client: TestClient, family):
        record = _doc(family)
        assert self._post(client, file_ids=[record.id], user_id="bob")[0].status_code == 400
        assert self._post(client, file_ids=[record.id], user_id="bob", tribe_id="work")[0].status_code == 400
        assert self._post(client, file_ids=[record.id], user_id="christian")[0].status_code == 400

    def test_legal_hold_blocks(self, client: TestClient, family):
        record = _doc(family, legal_hold=True)
        assert self._post(client, file_ids=[record.id])[0].status_code == 409

    def test_needs_multi_user(self, client: TestClient, family, monkeypatch):
        monkeypatch.setattr(settings, "multi_user_enabled", False)
        record = _doc(family)
        assert self._post(client, file_ids=[record.id])[0].status_code == 400


class TestFollowUp:
    def test_after_commit_refreshes_learns_and_delivers(self, family, tmp_path, monkeypatch):
        from app.utils import document_transfer
        from app.utils.document_transfer import TransferResult, after_commit

        processed = tmp_path / "brief.pdf"
        processed.write_bytes(b"%PDF")
        record = _doc(family, owner="julia", tribe=TRIBE, processed_file_path=str(processed))
        record.is_private = True
        family.commit()
        monkeypatch.setattr(settings, "vector_index_enabled", True)
        result = TransferResult(moved_ids=[record.id], previous_owners={record.id: "christian"})
        with (
            patch.object(document_transfer, "queue_privacy_reconciliation") as reconcile,
            patch.object(document_transfer, "queue_vector_reindex") as reindex,
            patch("app.utils.learned_identifiers.learn", return_value=1) as learn,
            patch("app.tasks.send_to_all.get_user_destination_count", return_value=1),
            patch("app.tasks.send_to_all.send_to_user_destinations") as send,
        ):
            queued = after_commit(family, result, target_id="julia", deliver=True)
        assert queued == 1
        reconcile.assert_called_once_with([record.id])
        reindex.assert_called_once_with([record.id])
        assert learn.call_args.kwargs == {"assigned": True}
        send.delay.assert_called_once_with(str(processed), "julia", record.id, from_tribe=True)

    def test_learning_accepts_handed_over_private_documents(self, family):
        from app.utils.learned_identifiers import _single_person

        record = _doc(family, owner="julia", tribe=TRIBE)
        record.is_private = True
        family.commit()
        assert _single_person(family, record) is None
        assert _single_person(family, record, assigned=True) == "julia"
        record.is_private = False
        assert _single_person(family, record, assigned=True) is None
