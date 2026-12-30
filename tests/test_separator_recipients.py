"""Separator sheets printed for a person route documents to that person's destinations (#1487)."""

import io
import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.api.separator_sheets import recipient_choices
from app.models import (
    DocumentRecipient,
    FileRecord,
    IntegrationDirection,
    SeparatorSheet,
    Tenant,
    Tribe,
    TribeMembership,
    UserIntegration,
    UserProfile,
)
from app.tasks.send_to_all import _dispatch_recipient_copies
from app.tasks.split_on_ingest import _sheets_before_parts
from app.utils.document_recipients import add_sheet_recipient, delivery_recipients, is_delivery_recipient
from app.utils.pass_on import holders
from app.utils.separator_codes import sheet_before, sheet_id_from_payload
from app.utils.shelf import lies_elsewhere
from app.utils.tribe_scope import ensure_personal_scope

TRIBE = "family"


@pytest.fixture
def family(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=TRIBE, tenant_id="default", name="Familie"))
    db_session.flush()
    db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id="christian", role="admin"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id="julia", role="member"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id="emma", role="member"))
    db_session.add(UserProfile(user_id="julia", display_name="Julia"))
    ensure_personal_scope(db_session, "christian")
    db_session.commit()
    return db_session


def _sheet(db: Session, sheet_id: str = "sheetJULIA01", recipient: str = "julia", by: str = "christian") -> str:
    db.add(SeparatorSheet(id=sheet_id, tenant_id="default", tribe_id=TRIBE, recipient_id=recipient, created_by=by))
    db.commit()
    return sheet_id


def _file(db: Session, owner: str = "christian", private: bool = False) -> FileRecord:
    record = FileRecord(
        filehash="h",
        original_filename="brief.pdf",
        local_filename="brief.pdf",
        file_size=10,
        owner_id=owner,
        tenant_id="default",
        tribe_id=TRIBE,
        is_private=private,
    )
    db.add(record)
    db.commit()
    return record


@pytest.mark.unit
class TestChoices:
    def test_admin_may_print_for_every_member(self, family):
        choices = recipient_choices(family, "christian")
        assert {(c["tribe_id"], c["user_id"]) for c in choices} == {
            (TRIBE, "*"),
            (TRIBE, "christian"),
            (TRIBE, "julia"),
            (TRIBE, "emma"),
        }
        assert next(c for c in choices if c["user_id"] == "julia")["label"] == "Julia"

    def test_member_may_print_for_themselves_or_everyone(self, family):
        assert [(c["tribe_id"], c["user_id"]) for c in recipient_choices(family, "julia")] == [
            (TRIBE, "*"),
            (TRIBE, "julia"),
        ]

    def test_anonymous_gets_nothing(self, family):
        assert recipient_choices(family, None) == []


@pytest.mark.unit
class TestRecording:
    def test_records_recipient_once_and_marks_first_use(self, family):
        record = _file(family)
        sheet_id = _sheet(family)
        assert add_sheet_recipient(family, record.id, sheet_id, "christian") == "julia"
        assert add_sheet_recipient(family, record.id, sheet_id, "christian") == "julia"
        family.commit()
        rows = family.query(DocumentRecipient).filter_by(file_id=record.id).all()
        assert [(r.user_id, r.reason, r.sheet_id) for r in rows] == [("julia", "addressee", sheet_id)]
        assert family.get(SeparatorSheet, sheet_id).first_used_file_id == record.id

    @pytest.mark.parametrize(
        ("on_sheet", "elsewhere", "readers"),
        [
            (["julia"], True, {"julia"}),
            (["julia", "christian"], False, {"julia"}),
            (["christian"], False, set()),
            (["julia", "emma"], True, {"julia", "emma"}),
        ],
    )
    def test_letter_lies_with_the_people_on_the_sheet(self, family, on_sheet, elsewhere, readers):
        """A sheet for Julia alone must not leave the letter with the person who scanned it."""
        record = _file(family)
        sheet_id = _sheet(family, recipient=on_sheet[0])
        family.get(SeparatorSheet, sheet_id).recipient_ids = json.dumps(on_sheet)
        add_sheet_recipient(family, record.id, sheet_id, "christian")
        family.commit()
        found = family.query(FileRecord.id).filter(lies_elsewhere(), FileRecord.id == record.id).first()
        assert (found is not None) is elsewhere
        assert holders(family, record.id) == readers == set(delivery_recipients(family, record.id))
        assert record.owner_id == "christian"

    def test_sheet_for_the_whole_tribe_keeps_the_letter_with_its_owner_too(self, family):
        record = _file(family)
        sheet_id = _sheet(family)
        family.get(SeparatorSheet, sheet_id).audience = "tribe"
        add_sheet_recipient(family, record.id, sheet_id, "christian")
        family.commit()
        assert family.query(FileRecord.id).filter(lies_elsewhere(), FileRecord.id == record.id).first() is None
        assert holders(family, record.id) == {"julia", "emma"}

    def test_private_document_gives_nobody_access(self, family):
        record = _file(family, private=True)
        add_sheet_recipient(family, record.id, _sheet(family), "christian")
        family.commit()
        assert holders(family, record.id) == set()

    def test_letter_made_private_later_follows_who_printed_the_sheet(self, family):
        record = _file(family, owner="emma")
        add_sheet_recipient(family, record.id, _sheet(family, by="christian"), "emma")
        family.commit()
        assert delivery_recipients(family, record.id) == ["julia"]
        record.is_private = True
        family.commit()
        assert delivery_recipients(family, record.id) == []

    def test_scan_owner_outside_the_tribe_routes_nothing(self, family):
        record = _file(family, owner="stranger")
        assert add_sheet_recipient(family, record.id, _sheet(family), "stranger") is None
        assert family.query(DocumentRecipient).count() == 0

    def test_recipient_who_left_the_tribe_routes_nothing(self, family):
        record = _file(family)
        sheet_id = _sheet(family)
        family.query(TribeMembership).filter_by(user_id="julia").delete()
        family.commit()
        assert add_sheet_recipient(family, record.id, sheet_id, "christian") is None

    def test_unknown_sheet_routes_nothing(self, family):
        record = _file(family)
        assert add_sheet_recipient(family, record.id, "nope", "christian") is None
        assert add_sheet_recipient(family, record.id, None, "christian") is None

    @pytest.mark.parametrize("mismatch", ["owner", "tenant", "intake_tribe"])
    def test_sheet_cannot_route_a_different_owners_or_tribes_scan(self, family, mismatch, monkeypatch):
        """Membership of the supplied owner alone is insufficient to route a scan."""
        monkeypatch.setattr("app.config.settings.multi_user_enabled", True)
        record = _file(family)
        sheet_id = _sheet(family)
        sheet = family.get(SeparatorSheet, sheet_id)
        if mismatch == "owner":
            record.owner_id = "emma"
        elif mismatch == "tenant":
            sheet.tenant_id = "different"
        else:
            family.add(Tribe(id="other", tenant_id="default", name="Other Tribe"))
            family.flush()
            family.add(TribeMembership(tenant_id="default", tribe_id="other", user_id="christian", role="admin"))
            record.tribe_id = "other"
            record.tribe_intake = True
            record.assignment_pending = True
        family.commit()
        assert add_sheet_recipient(family, record.id, sheet_id, "christian") is None
        assert sheet.first_used_file_id is None
        assert family.query(DocumentRecipient).count() == 0


@pytest.mark.unit
class TestDeliveryRecipients:
    def test_recipient_gets_a_copy_owner_does_not_count(self, family):
        record = _file(family)
        add_sheet_recipient(family, record.id, _sheet(family), "christian")
        family.add(DocumentRecipient(file_id=record.id, user_id="christian", tribe_id=TRIBE, reason="separator_sheet"))
        family.commit()
        assert delivery_recipients(family, record.id) == ["julia"]
        assert is_delivery_recipient(family, record.id, "julia")
        assert not is_delivery_recipient(family, record.id, "emma")

    def test_private_document_only_for_sheets_the_owner_printed(self, family):
        record = _file(family, private=True)
        add_sheet_recipient(family, record.id, _sheet(family, by="christian"), "christian")
        family.commit()
        assert delivery_recipients(family, record.id) == ["julia"]

        other = _file(family, owner="emma", private=True)
        add_sheet_recipient(family, other.id, _sheet(family, sheet_id="sheetJULIA02", by="christian"), "emma")
        family.commit()
        assert delivery_recipients(family, other.id) == []

    def test_dispatch_queues_recipient_with_destination(self, family):
        record = _file(family)
        add_sheet_recipient(family, record.id, _sheet(family), "christian")
        family.add(
            UserIntegration(
                owner_id="julia",
                direction=IntegrationDirection.DESTINATION,
                integration_type="DROPBOX",
                name="Julia",
                is_active=True,
            )
        )
        family.commit()
        task = MagicMock()

        @contextmanager
        def session():
            yield family

        with (
            patch("app.tasks.send_to_all.SessionLocal", session),
            patch("app.tasks.send_to_all.get_user_destination_count", return_value=1),
        ):
            assert _dispatch_recipient_copies("/tmp/x.pdf", record.id, task) == 1
        task.delay.assert_called_once_with("/tmp/x.pdf", "julia", record.id)

    @pytest.mark.parametrize(
        ("person", "outcome"), [("julia", "Queued"), ("emma", "owner_mismatch"), ("stranger", "owner_mismatch")]
    )
    def test_worker_delivers_to_recipients_only(self, family, tmp_path, monkeypatch, person, outcome):
        """The real task, with its guard: a recipient is not the owner of the document and still gets the copy."""
        from app.tasks.send_to_all import send_to_user_destinations

        record = _file(family)
        add_sheet_recipient(family, record.id, _sheet(family), "christian")
        for user in ("julia", "emma"):
            family.add(
                UserIntegration(
                    owner_id=user,
                    direction=IntegrationDirection.DESTINATION,
                    integration_type="DROPBOX",
                    name=user,
                    is_active=True,
                )
            )
        family.commit()
        pdf = tmp_path / "letter.pdf"
        pdf.write_bytes(b"%PDF")

        @contextmanager
        def session():
            yield family

        @contextmanager
        def lock(db, owner, **kwargs):
            yield

        monkeypatch.setattr("app.database.SessionLocal", session)
        monkeypatch.setattr("app.tasks.send_to_all.SessionLocal", session)
        monkeypatch.setattr("app.tasks.send_to_all.log_task_progress", MagicMock())
        monkeypatch.setattr("app.services.account_lifecycle_lock.account_lifecycle_lock", lock)
        with patch("app.tasks.upload_to_user_integration.upload_to_user_integration.delay") as upload:
            upload.return_value.id = "t1"
            result = send_to_user_destinations(str(pdf), person, record.id)
        assert outcome in (result["status"], result.get("reason"))
        assert upload.call_count == (1 if person == "julia" else 0)

    def test_other_tasks_still_refuse_a_recipient(self, family, monkeypatch):
        from app.tasks.retry_config import BaseTaskWithRetry

        record = _file(family)
        add_sheet_recipient(family, record.id, _sheet(family), "christian")
        family.commit()

        @contextmanager
        def session():
            yield family

        class OwnerTask(BaseTaskWithRetry):
            def run(self, file_id, owner_id):
                raise AssertionError("must not run")

        monkeypatch.setattr("app.database.SessionLocal", session)
        assert OwnerTask()(record.id, "julia") == {"status": "skipped", "reason": "owner_mismatch"}

    def test_dispatch_never_raises(self):
        with patch("app.tasks.send_to_all.SessionLocal", side_effect=RuntimeError("db down")):
            assert _dispatch_recipient_copies("/tmp/x.pdf", 1, MagicMock()) == 0


@pytest.mark.unit
class TestSheetsBeforeParts:
    def test_each_part_gets_the_sheet_in_front_of_it(self):
        codes = {0: "A", 3: "B"}
        assert sheet_before(1, codes, [0]) == "A"
        assert sheet_before(5, codes, [3, 4]) == "B"  # blank back of the sheet in between
        assert sheet_before(2, codes, [0]) is None  # content page in between
        assert sheet_before(0, codes, []) is None

    def test_from_stored_values(self):
        parts = {
            "parts": [{"start_page": 0, "end_page": 1}, {"start_page": 3, "end_page": 4}],
            "skipped_pages": [2],
            "separator_codes": {"2": "B"},
        }
        assert _sheets_before_parts({"parts": json.dumps(parts)}) == [None, "B"]
        assert _sheets_before_parts({"parts": json.dumps({"parts": []})}) == []

    def test_payload(self):
        assert sheet_id_from_payload("DE-SEP:1:abc") == "abc"
        assert sheet_id_from_payload("DE-SEP:1:") == ""
        assert sheet_id_from_payload("DE-SEP:2:abc") == ""
        assert sheet_id_from_payload("DE-SEP:1:unexpected:payload") == ""
        assert sheet_id_from_payload("DE-SEP:1:" + "a" * 33) == ""
        assert sheet_id_from_payload("https://x") is None


@pytest.mark.integration
class TestPrintForAPerson:
    def test_prints_and_stores_sheets(self, client: TestClient, family, monkeypatch):
        monkeypatch.setattr("app.api.separator_sheets.get_current_owner_id", lambda request: "christian")
        response = client.get(f"/api/separator-sheets.pdf?count=3&recipient={TRIBE}:julia")
        assert response.status_code == 200
        assert len(PdfReader(io.BytesIO(response.content)).pages) == 3
        sheets = family.query(SeparatorSheet).all()
        assert len(sheets) == 3 and {s.recipient_id for s in sheets} == {"julia"}
        assert {s.created_by for s in sheets} == {"christian"}

    def test_member_cannot_print_for_someone_else(self, client: TestClient, family, monkeypatch):
        monkeypatch.setattr("app.api.separator_sheets.get_current_owner_id", lambda request: "julia")
        response = client.get(f"/api/separator-sheets.pdf?count=1&recipient={TRIBE}:emma")
        assert response.status_code == 403
        assert family.query(SeparatorSheet).count() == 0

    def test_page_lists_recipients(self, client: TestClient, family, monkeypatch):
        monkeypatch.setattr("app.utils.user_scope.get_current_owner_id", lambda request: "christian")

        @contextmanager
        def session():
            yield family

        with patch("app.database.SessionLocal", session):
            response = client.get("/account/separator-sheets")
        assert response.status_code == 200
        assert (
            f'value="{TRIBE}:julia"' in response.text
            and 'data-person-color="sky"' in response.text
            and "Familie" in response.text
        )
        assert f'value="{TRIBE}:*"' in response.text
