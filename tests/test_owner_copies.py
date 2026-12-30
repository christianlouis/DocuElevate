"""A Tribe decides whether letters for other members are also filed with the person who scanned them."""

import json
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.api.tribes import TribeDeliverySettings, get_tribe_delivery_settings, update_tribe_delivery_settings
from app.models import (
    DocumentRecipient,
    FileRecord,
    IntegrationDirection,
    SeparatorSheet,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSettings,
    UserIntegration,
)
from app.tasks import send_to_all
from app.utils.document_recipients import add_sheet_recipient, owner_gets_copy

pytestmark = pytest.mark.unit


@pytest.fixture
def db(db_session, monkeypatch):
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default"))
    for tribe, people in {"home": {"chris": "admin", "julia": "member"}, "other": {"stranger": "admin"}}.items():
        db_session.add(Tribe(id=tribe, tenant_id="default", name=tribe))
        db_session.flush()
        for user, role in people.items():
            db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe, user_id=user, role=role))
    db_session.commit()

    @contextmanager
    def session():
        yield db_session

    monkeypatch.setattr(send_to_all, "SessionLocal", session)
    monkeypatch.setattr(send_to_all, "queue_tribe_webhooks", MagicMock())
    return db_session


def _storage(db, *people):
    for user in people:
        db.add(
            UserIntegration(
                owner_id=user,
                direction=IntegrationDirection.DESTINATION,
                integration_type="DROPBOX",
                name=user,
                is_active=True,
            )
        )
    db.commit()


def _switch(db, on, tribe="home"):
    db.add(TribeSettings(tribe_id=tribe, file_owner_copies=on))
    db.commit()


def _letter(db, *on_sheet):
    record = FileRecord(
        filehash="h",
        original_filename="letter.pdf",
        local_filename="letter.pdf",
        file_size=1,
        owner_id="chris",
        tenant_id="default",
        tribe_id="home",
    )
    db.add(record)
    if on_sheet:
        db.add(
            SeparatorSheet(
                id="sheetSHEET01",
                tenant_id="default",
                tribe_id="home",
                recipient_id=on_sheet[0],
                recipient_ids=json.dumps(on_sheet),
                created_by="chris",
            )
        )
    db.commit()
    if on_sheet:
        add_sheet_recipient(db, record.id, "sheetSHEET01", "chris")
        db.commit()
    return record.id


def _dispatch(file_id):
    """Return who the letter is filed with; ``*`` stands for the destinations of the instance."""
    user_task, global_task = MagicMock(), MagicMock()
    send_to_all.dispatch_document_destinations(
        "/tmp/letter.pdf", owner_id="chris", file_id=file_id, user_task=user_task, global_task=global_task
    )
    people = {call.args[1] for call in user_task.delay.call_args_list}
    return people | ({"*"} if global_task.delay.called else set())


@pytest.mark.parametrize(
    ("switch", "on_sheet", "filed_with"),
    [
        (None, ["julia"], {"chris", "julia"}),
        (True, ["julia"], {"chris", "julia"}),
        (False, ["julia"], {"julia"}),
        (False, ["julia", "chris"], {"chris", "julia"}),
        (False, ["chris"], {"chris"}),
        (False, [], {"chris"}),
    ],
)
def test_who_gets_a_file(db, switch, on_sheet, filed_with):
    _storage(db, "chris", "julia")
    if switch is not None:
        _switch(db, switch)
    assert _dispatch(_letter(db, *on_sheet)) == filed_with


def test_letter_nobody_else_can_file_goes_to_its_owner(db):
    _storage(db, "chris")
    _switch(db, False)
    assert _dispatch(_letter(db, "julia")) == {"chris"}


def test_instance_destinations_are_skipped_too(db, monkeypatch):
    """An owner without a storage of their own uses the one of the instance. The switch counts there as well."""
    monkeypatch.setattr(send_to_all.settings, "strict_user_destination_routing", False)
    _storage(db, "julia")
    letter = _letter(db, "julia")
    assert _dispatch(letter) == {"julia", "*"}
    _switch(db, False)
    assert _dispatch(letter) == {"julia"}


def test_switch_of_another_tribe_does_not_count(db):
    _switch(db, False, tribe="other")
    assert owner_gets_copy(db, _letter(db, "julia")) is True


def test_person_who_left_the_tribe_does_not_keep_the_letter_from_its_owner(db):
    _storage(db, "chris", "julia")
    _switch(db, False)
    letter = _letter(db, "julia")
    db.query(TribeMembership).filter_by(user_id="julia").delete()
    db.commit()
    assert _dispatch(letter) == {"chris"}


def test_failed_check_files_with_the_owner(db, monkeypatch):
    _storage(db, "chris", "julia")
    _switch(db, False)
    letter = _letter(db, "julia")
    monkeypatch.setattr("app.utils.document_recipients.owner_gets_copy", MagicMock(side_effect=RuntimeError))
    assert _dispatch(letter) == {"chris", "julia"}


def test_copy_without_an_addressee_keeps_the_owner(db):
    """A letter passed on is still the owner's own letter."""
    _switch(db, False)
    letter = _letter(db)
    db.add(DocumentRecipient(file_id=letter, user_id="julia", tribe_id="home", reason="passed_on"))
    db.commit()
    assert owner_gets_copy(db, letter) is True


class TestApi:
    @pytest.fixture
    def as_user(self, monkeypatch):
        def become(user):
            monkeypatch.setattr("app.api.tribes._current_user_id", lambda request: user)

        return become

    def test_admin_switches_and_members_read(self, db, as_user):
        as_user("chris")
        assert get_tribe_delivery_settings(None, "home", db)["file_owner_copies"] is True
        body = TribeDeliverySettings(file_owner_copies=False)
        assert update_tribe_delivery_settings(None, "home", body, db)["file_owner_copies"] is False
        as_user("julia")
        assert get_tribe_delivery_settings(None, "home", db)["file_owner_copies"] is False
        as_user("stranger")
        assert get_tribe_delivery_settings(None, "other", db)["file_owner_copies"] is True

    @pytest.mark.parametrize("user", ["julia", "stranger"])
    def test_only_an_admin_of_this_tribe_changes_it(self, db, as_user, user):
        as_user(user)
        with pytest.raises(HTTPException) as refused:
            update_tribe_delivery_settings(None, "home", TribeDeliverySettings(file_owner_copies=False), db)
        assert refused.value.status_code in (403, 404)
        assert db.get(TribeSettings, "home") is None

    def test_other_tribes_cannot_read_it(self, db, as_user):
        as_user("stranger")
        with pytest.raises(HTTPException) as refused:
            get_tribe_delivery_settings(None, "home", db)
        assert refused.value.status_code in (403, 404)
