"""Letters that lie with the person they are addressed to: compartments, search, taking back, and the source (#1142)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.models import DocumentRecipient, DocumentSplitProposal, FileRecord, FileShare, TribeMembership, UserIntegration
from app.utils import pass_on
from app.utils.document_recipients import delivery_recipients
from app.utils.letter_search import find_letters
from app.utils.shelf import build_shelf
from app.utils.stack_people import address_by_source
from app.utils.user_scope import get_file_role
from tests.next_pages import make_letter, signed_in
from tests.test_next_letter import show, value
from tests.test_next_stack import browser  # noqa: F401 - browser is a fixture
from tests.test_stack_people import TO_CHRIS, TO_JULIA, tribe  # noqa: F401 - tribe is a fixture


def addressed(db, *people: str, title: str = "lease") -> FileRecord:
    letter = db.get(FileRecord, make_letter(db, "chris", title))
    pass_on.address_to(db, letter, list(people))
    db.commit()
    return letter


def compartments(client, user: str) -> dict[str, int]:
    """Return how many letters every compartment of the start page holds for *user*."""
    with signed_in(client, user), patch("app.views.next_start.build_shelf") as built:
        seen = []
        built.side_effect = lambda *args, **kwargs: seen.append(build_shelf(*args, **kwargs)) or seen[-1]
        assert client.get("/").status_code == 200
    return {str(one.person.user_id): one.total for one in seen[-1]}


def found(client, user: str, query: str = "") -> list[tuple[int, list[str]]]:
    """Return the letters *user* finds, each with the people it lies with."""
    seen = []
    with signed_in(client, user), patch("app.views.next_find.find_letters") as find:
        find.side_effect = lambda *args, **kwargs: seen.append(find_letters(*args, **kwargs)) or seen[-1]
        assert client.get(f"/files{query}").status_code == 200
    return [(one.file_id, [person.user_id for person in one.people]) for one in seen[-1].letters]


@pytest.mark.integration
class TestWhereItLies:
    @pytest.mark.parametrize(
        ("people", "chris", "julia"), [(["julia"], 0, 1), (["chris", "julia"], 1, 1), (["chris"], 1, 0), ([], 1, 0)]
    )
    def test_compartments(self, client, db_session, tribe, people, chris, julia):  # noqa: F811
        addressed(db_session, *people)
        shelf = compartments(client, "chris")
        assert (shelf["chris"], shelf["julia"]) == (chris, julia)

    def test_search_names_the_addressee(self, client, db_session, tribe):  # noqa: F811
        letter = addressed(db_session, "julia")
        assert found(client, "chris") == [(letter.id, ["julia"])]
        assert found(client, "chris", "?search=julia") == [(letter.id, ["julia"])]
        assert found(client, "chris", "?search=chris") == []
        assert found(client, "chris", "?show=shared") == []  # it lies with one person, although two can open it

    def test_letter_for_both_is_shared(self, client, db_session, tribe):  # noqa: F811
        letter = addressed(db_session, "chris", "julia")
        assert found(client, "chris", "?show=shared") == [(letter.id, ["chris", "julia"])]

    def test_back_with_the_owner_when_the_person_leaves(self, client, db_session, tribe):  # noqa: F811
        addressed(db_session, "julia")
        db_session.query(TribeMembership).filter_by(tribe_id="sonntag", user_id="julia").delete()
        db_session.commit()
        assert compartments(client, "chris")["chris"] == 1

    def test_handing_over_ends_the_address(self, client, db_session, tribe):  # noqa: F811
        letter = addressed(db_session, "chris", "julia")
        with signed_in(client, "chris"):
            reply = client.post(
                "/api/files/owner-transfer",
                json={"file_ids": [letter.id], "user_id": "emma", "tribe_id": "sonntag", "visibility": "private"},
            )
        assert reply.status_code == 200
        db_session.expire_all()
        assert db_session.get(FileRecord, letter.id).owner_id == "emma"
        assert delivery_recipients(db_session, letter.id) == []


@pytest.mark.integration
class TestBringBack:
    def test_only_the_owner_and_without_the_sharing_feature(self, client, db_session, tribe):  # noqa: F811
        letter = addressed(db_session, "julia")
        url = f"/api/files/{letter.id}/bring-back"
        with signed_in(client, "zoe"):
            assert client.post(url).status_code == 404
        with signed_in(client, "julia"):
            assert client.post(url).status_code == 403
        assert pass_on.addressees(db_session, letter.id) == ["julia"]
        with signed_in(client, "chris"), patch("app.utils.features.feature_enabled", return_value=False):
            assert client.post(url).json()["taken_from"] == 1
            assert client.post(url).json()["taken_from"] == 0
        db_session.expire_all()
        assert get_file_role(db_session.get(FileRecord, letter.id), "julia", db_session) is None
        assert delivery_recipients(db_session, letter.id) == []
        assert compartments(client, "chris")["chris"] == 1

    def test_on_the_page(self, client, db_session, tribe, browser):  # noqa: F811
        letter = addressed(db_session, "julia")
        with signed_in(client, "chris"):
            calls: list = []
            page = show(client, browser, letter.id, calls)
            assert "Julia" in value(page, "person")
            page.locator("[data-field=person]").click()
            page.locator("[data-bring-back]").click()
            assert "Chris Sonntag" in value(page, "person")
            assert calls == []  # there is still time for "Undo"
            page.locator("#letter-back").click()  # leaving the page sends it
            page.wait_for_url("**/files")
            assert calls == [(f"/api/files/{letter.id}/bring-back", None)]
            assert page.problems == []
        db_session.expire_all()
        assert db_session.query(FileShare).filter_by(file_id=letter.id).count() == 0


@pytest.fixture
def scanned(db_session, tribe):  # noqa: F811
    """Return a function that makes a letter from the personal scanner of Chris."""
    source = UserIntegration(
        owner_id="chris",
        direction="SOURCE",
        integration_type="IMAP",
        name="Scanner",
        config=json.dumps({"address_to_tribe": True}),
    )
    db_session.add(source)
    db_session.commit()

    def make(text: str = TO_JULIA, **fields) -> int:
        return make_letter(db_session, "chris", "scan", ocr_text=text, source_integration_id=source.id, **fields)

    make.source = source
    return make


@pytest.mark.integration
class TestSource:
    def test_letter_goes_to_the_person_it_names(self, db_session, scanned):
        letter = scanned()
        assert address_by_source(db_session, letter) == "julia"
        assert delivery_recipients(db_session, letter) == ["julia"]
        assert db_session.get(FileRecord, letter).owner_id == "chris"
        assert address_by_source(db_session, letter) is None  # reading it again changes nothing

    def test_not_again_after_it_was_brought_back(self, db_session, scanned):
        letter = scanned()
        address_by_source(db_session, letter)
        pass_on.bring_back(db_session, db_session.get(FileRecord, letter))
        db_session.commit()
        assert address_by_source(db_session, letter) is None

    @pytest.mark.parametrize("config", [None, "{}", '{"address_to_tribe": false}', '{"address_to_tribe": "yes"}', "x"])
    def test_off_unless_switched_on(self, db_session, scanned, config):
        scanned.source.config = config
        db_session.commit()
        assert address_by_source(db_session, scanned()) is None

    @pytest.mark.parametrize(
        ("text", "fields"),
        [
            (TO_CHRIS, {}),
            (f"{TO_JULIA}\n{TO_CHRIS}", {}),  # names both
            ("Zoe Sonntag\nOther Street 1", {}),  # from another Tribe
            ("", {}),
            (TO_JULIA, {"is_private": True}),
            (TO_JULIA, {"protection_level": "E"}),
            (TO_JULIA, {"created_at": datetime.now(timezone.utc) - timedelta(days=30)}),
        ],
    )
    def test_stays_with_the_owner(self, db_session, scanned, text, fields):
        letter = scanned(text, **fields)
        assert address_by_source(db_session, letter) is None
        assert db_session.query(DocumentRecipient).filter_by(file_id=letter).count() == 0

    @pytest.mark.parametrize(("status", "person"), [("needs_review", None), ("applied", None), ("single", "julia")])
    def test_a_stack_waits_for_the_split_page(self, db_session, scanned, status, person):
        letter = scanned()
        db_session.add(DocumentSplitProposal(file_id=letter, status=status, detector_version=1))
        db_session.commit()
        assert address_by_source(db_session, letter) == person

    def test_a_failure_leaves_the_letter_alone(self, db_session, scanned):
        letter = scanned()
        with patch("app.utils.stack_people.people_by_page", side_effect=RuntimeError):
            assert address_by_source(db_session, letter) is None

    def test_the_switch_must_be_a_boolean(self):
        from fastapi import HTTPException

        from app.api.integrations import _validate_ai_processing_config

        _validate_ai_processing_config({"address_to_tribe": True})
        with pytest.raises(HTTPException):
            _validate_ai_processing_config({"address_to_tribe": "yes"})
