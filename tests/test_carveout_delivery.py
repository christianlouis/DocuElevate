"""Carve-out review and copy delivery (#1145)."""

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import (
    CarveoutDelivery,
    DocumentRecipient,
    FileProcessingStep,
    FileRecord,
    FileShare,
    IntegrationDirection,
    RecipientClassification,
    RecipientProfile,
    Tenant,
    Tribe,
    TribeMembership,
    UserIntegration,
)
from app.tasks.carveout import classify_batch
from app.utils.carveout_delivery import deliver_batch, delivery_report, report_csv, withdraw
from app.utils.document_recipients import delivery_recipients

TRIBE = "family"
OTHER = "work"
UPLOAD = "app.tasks.upload_to_user_integration.upload_to_user_integration.delay"


@pytest.fixture
def tribe(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=TRIBE, tenant_id="default", name="Familie"))
    db_session.add(Tribe(id=OTHER, tenant_id="default", name="Arbeit"))
    db_session.flush()
    for user, role in (("christian", "admin"), ("julia", "member"), ("emma", "member")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=user, role=role))
    db_session.add(TribeMembership(tenant_id="default", tribe_id=OTHER, user_id="bob", role="admin"))
    for owner, name in (("julia", "Julia Dropbox"), ("emma", "Emma Drive"), ("emma", "Emma Nextcloud")):
        db_session.add(
            UserIntegration(
                owner_id=owner,
                direction=IntegrationDirection.DESTINATION,
                integration_type="DROPBOX",
                name=name,
                config="{}",
                is_active=True,
            )
        )
    db_session.commit()
    return db_session


def _classified(db: Session, tmp_path, n: int, decision: str, recipients: list[str], **extra) -> FileRecord:
    path = tmp_path / f"doc{n}.pdf"
    path.write_bytes(b"%PDF-1.4")
    record = FileRecord(
        filehash=f"h{n}",
        original_filename=f"doc{n}.pdf",
        local_filename=f"doc{n}.pdf",
        processed_file_path=str(path),
        file_size=1,
        owner_id="christian",
        tribe_id=TRIBE,
        is_private=n % 2 == 0,
    )
    db.add(record)
    db.flush()
    db.add(
        RecipientClassification(
            file_id=record.id,
            tribe_id=TRIBE,
            run_by="christian",
            decision=decision,
            category=extra.get("category", "other"),
            confidence=0.9,
            recipients=json.dumps(recipients),
            evidence="[]",
            classifier_version=1,
        )
    )
    db.commit()
    return record


@pytest.fixture
def three(tribe, tmp_path):
    a = _classified(tribe, tmp_path, 1, "auto", ["julia"])
    b = _classified(tribe, tmp_path, 2, "shared", ["christian", "emma"])
    c = _classified(tribe, tmp_path, 3, "review", ["julia"], category="health")
    return a, b, c


def _confirm(db: Session, record: FileRecord, people: list[str]) -> None:
    row = db.query(RecipientClassification).filter_by(file_id=record.id).one()
    row.confirmed_recipients = json.dumps(people)
    db.commit()


def _fingerprint(db: Session) -> list[tuple]:
    db.expire_all()
    files = [(r.id, r.owner_id, r.tribe_id, r.is_private, r.processed_file_path) for r in db.query(FileRecord)]
    shares = [(s.file_id, s.shared_with_user_id) for s in db.query(FileShare)]
    return files + shares


@pytest.mark.unit
class TestDeliver:
    def test_one_copy_per_person_and_destination_and_none_twice(self, tribe, three):
        a, b, c = three
        _confirm(tribe, b, ["christian", "emma"])
        _confirm(tribe, c, ["julia", "emma"])
        before = _fingerprint(tribe)
        with patch(UPLOAD) as upload:
            result = deliver_batch(tribe, TRIBE, "christian", 0, 50)
        # a: julia (1 destination); b: emma (2); c: julia (1) + emma (2). The owner gets no copy.
        assert result["queued"] == 6 and upload.call_count == 6
        targets = {(r.file_id, r.user_id, r.destination_id) for r in tribe.query(CarveoutDelivery)}
        assert len(targets) == 6
        with patch(UPLOAD) as upload:
            again = deliver_batch(tribe, TRIBE, "christian", 0, 50)
        assert again["queued"] == 0 and upload.call_count == 0
        assert tribe.query(CarveoutDelivery).count() == 6
        assert _fingerprint(tribe) == before
        assert {(r.file_id, r.user_id, r.reason) for r in tribe.query(DocumentRecipient)} == {
            (a.id, "julia", "carveout"),
            (b.id, "emma", "carveout"),
            (c.id, "julia", "carveout"),
            (c.id, "emma", "carveout"),
        }

    def test_undecided_and_nobody_else_get_nothing(self, tribe, three):
        _, b, c = three
        _confirm(tribe, c, [])
        with patch(UPLOAD) as upload:
            deliver_batch(tribe, TRIBE, "christian", 0, 50)
        assert {call.args[2] for call in upload.call_args_list} == {three[0].id}
        assert b.id not in {r.file_id for r in tribe.query(CarveoutDelivery)}

    def test_private_document_reaches_confirmed_recipient(self, tribe, three):
        _, b, _ = three
        assert b.is_private
        _confirm(tribe, b, ["emma"])
        with patch(UPLOAD):
            deliver_batch(tribe, TRIBE, "christian", 0, 50)
        assert delivery_recipients(tribe, b.id) == ["emma"]

    def test_queue_failure_is_retried_next_run(self, tribe, three):
        with patch(UPLOAD, side_effect=RuntimeError("broker down")):
            assert deliver_batch(tribe, TRIBE, "christian", 0, 50)["queued"] == 0
        assert {r.status for r in tribe.query(CarveoutDelivery)} == {"queue_failed"}
        assert delivery_report(tribe, TRIBE, "christian")["per_person"] == {"julia": {"failed": 1}}
        with patch(UPLOAD) as upload:
            assert deliver_batch(tribe, TRIBE, "christian", 0, 50)["queued"] == 1
        assert upload.call_count == 1

    def test_decision_survives_a_new_dry_run(self, tribe, three):
        _, _, c = three
        c.ocr_text = "Frau Julia Krakau"
        tribe.add(RecipientProfile(tribe_id=TRIBE, label="Julia", user_id="julia", names='["Julia Krakau"]'))
        _confirm(tribe, c, ["julia", "emma"])
        classify_batch(tribe, TRIBE, "christian", 0, 50)
        row = tribe.query(RecipientClassification).filter_by(file_id=c.id).one()
        assert json.loads(row.confirmed_recipients) == ["julia", "emma"]


@pytest.mark.unit
class TestReport:
    def test_states_per_person_and_withdraw(self, tribe, three):
        a, b, _ = three
        _confirm(tribe, b, ["emma"])
        with patch(UPLOAD):
            deliver_batch(tribe, TRIBE, "christian", 0, 50)
        julia_dest = tribe.query(UserIntegration).filter_by(owner_id="julia").one().id
        emma_dests = [r.id for r in tribe.query(UserIntegration).filter_by(owner_id="emma")]
        tribe.add(
            FileProcessingStep(file_id=a.id, step_name=f"upload_to_user_integration_{julia_dest}", status="success")
        )
        tribe.add(
            FileProcessingStep(
                file_id=b.id,
                step_name=f"upload_to_user_integration_{emma_dests[0]}",
                status="failure",
                error_message="quota exceeded",
            )
        )
        tribe.commit()
        report = delivery_report(tribe, TRIBE, "christian")
        assert report["per_person"] == {"julia": {"delivered": 1}, "emma": {"failed": 1, "waiting": 1}}
        assert report["undecided"] == 1
        failed = next(r for r in report["rows"] if r["state"] == "failed")
        assert failed["error"] == "quota exceeded"
        csv_text = report_csv(report["rows"])
        assert csv_text.splitlines()[0] == "file_id,title,person,destination,state,error,location"

        delivery = tribe.query(CarveoutDelivery).filter_by(file_id=a.id).one()
        withdraw(tribe, delivery)
        tribe.commit()
        assert delivery_report(tribe, TRIBE, "christian")["per_person"]["julia"] == {"withdrawn": 1}
        assert tribe.query(DocumentRecipient).filter_by(file_id=a.id, user_id="julia").count() == 0
        with patch(UPLOAD) as upload:
            deliver_batch(tribe, TRIBE, "christian", 0, 50)
        assert upload.call_count == 0  # a withdrawn copy is not sent again

    def test_csv_neutralises_formulas(self):
        text = report_csv([{"file_id": 1, "title": "=HYPERLINK(1)", "person": "julia"}])
        assert "'=HYPERLINK(1)" in text


@pytest.mark.integration
class TestApi:
    def _as(self, monkeypatch, user: str) -> None:
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: user)

    def test_decide_deliver_and_report(self, client: TestClient, tribe, three, monkeypatch):
        _, b, c = three
        self._as(monkeypatch, "christian")
        base = f"/api/tribes/{TRIBE}/carveout"
        response = client.post(f"{base}/decisions", json={"file_ids": [b.id, c.id], "people": ["emma"]})
        assert response.status_code == 200 and response.json() == {"updated": 2}
        assert client.post(f"{base}/decisions", json={"file_ids": [b.id], "people": ["bob"]}).status_code == 400
        assert client.post(f"{base}/decisions", json={"file_ids": [999999], "people": []}).status_code == 404
        rows = client.get(f"{base}/results?decision=review").json()
        assert rows[0]["confirmed_recipients"] == ["emma"]
        with patch("app.api.carveout.carveout_deliver.delay", return_value=MagicMock(id="t1")) as delay:
            assert client.post(f"{base}/deliver").status_code == 202
        assert delay.call_args.kwargs == {"tribe_id": TRIBE, "run_by": "christian"}
        with patch(UPLOAD):
            deliver_batch(tribe, TRIBE, "christian", 0, 50)
        report = client.get(f"{base}/deliveries").json()
        assert set(report["per_person"]) == {"julia", "emma"}
        download = client.get(f"{base}/deliveries.csv")
        assert download.status_code == 200 and download.headers["content-type"].startswith("text/csv")
        delivery_id = report["rows"][0]["id"]
        assert client.post(f"{base}/deliveries/{delivery_id}/withdraw").json()["status"] == "withdrawn"

    @pytest.mark.parametrize("user", ["julia", "bob"])
    def test_member_and_other_tribe_admin_are_refused(self, client: TestClient, tribe, three, monkeypatch, user):
        with patch(UPLOAD):
            deliver_batch(tribe, TRIBE, "christian", 0, 50)
        delivery_id = tribe.query(CarveoutDelivery.id).first()[0]
        self._as(monkeypatch, user)
        base = f"/api/tribes/{TRIBE}/carveout"
        calls = [
            client.post(f"{base}/decisions", json={"file_ids": [three[0].id], "people": []}),
            client.post(f"{base}/deliver"),
            client.get(f"{base}/deliveries"),
            client.get(f"{base}/deliveries.csv"),
            client.post(f"{base}/deliveries/{delivery_id}/withdraw"),
        ]
        assert all(r.status_code in (403, 404) for r in calls), [r.status_code for r in calls]
        tribe.expire_all()
        assert tribe.get(CarveoutDelivery, delivery_id).status == "queued"

    def test_other_tribe_admin_cannot_withdraw_through_own_tribe(self, client: TestClient, tribe, three, monkeypatch):
        with patch(UPLOAD):
            deliver_batch(tribe, TRIBE, "christian", 0, 50)
        delivery_id = tribe.query(CarveoutDelivery.id).first()[0]
        self._as(monkeypatch, "bob")
        assert client.post(f"/api/tribes/{OTHER}/carveout/deliveries/{delivery_id}/withdraw").status_code == 404
