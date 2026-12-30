"""Letting a member of the Tribe read all your letters, and taking it back."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.api.knowledge import _qdrant_authorization_scope
from app.config import settings
from app.models import (
    AuditLog,
    DocumentRecipient,
    DocumentSplitProposal,
    FileRecord,
    FileShare,
    ReadingGrant,
    TribeMembership,
)
from app.utils import reading_grants
from app.utils.user_scope import apply_owner_filter, get_file_role
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in

API = "/api/reading-grants"
PAGE = "/account/readers"


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    """Anna scans for everybody, Ben lets others read, Carol and Dora read. Zoe is in another Tribe."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    people = {"anna": "Anna", "ben": "Ben Sonntag", "carol": "Carol", "dora": "Dora"}
    make_tribe(db_session, "sonntag", people, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def grant(db, giver: str, reader: str) -> None:
    db.add(ReadingGrant(giver_id=giver, reader_id=reader))
    db.commit()


def recipient(db, file_id: int, user_id: str, reason: str = "addressee", share: bool = True) -> None:
    """Record *user_id* as somebody the letter is for, with the access that addressing it gives."""
    db.add(DocumentRecipient(file_id=file_id, user_id=user_id, tribe_id="sonntag", reason=reason))
    owner_id = db.get(FileRecord, file_id).owner_id
    if share and user_id != owner_id:
        db.add(FileShare(file_id=file_id, owner_id=owner_id, shared_with_user_id=user_id, role="viewer"))
    db.commit()


def reads(db, user_id: str, file_id: int) -> bool:
    """Return whether *user_id* may read the letter. Lists and the single letter must agree."""
    with patch("app.auth.get_current_user", return_value={"sub": user_id}):
        query = apply_owner_filter(db.query(FileRecord.id), SimpleNamespace(state=SimpleNamespace(), headers={}))
        listed = file_id in {row.id for row in query}
    role = get_file_role(db.get(FileRecord, file_id), user_id, db)
    assert listed == (role is not None)
    return listed


@pytest.mark.integration
class TestWhatItOpens:
    def test_own_letters_until_taken_back(self, db_session, tribe):
        letter = make_letter(db_session, "ben", "Vertrag")
        assert not reads(db_session, "carol", letter)
        grant(db_session, "ben", "carol")
        later = make_letter(db_session, "ben", "Rechnung")
        assert reads(db_session, "carol", letter) and reads(db_session, "carol", later)
        assert get_file_role(db_session.get(FileRecord, letter), "carol", db_session) == "viewer"
        assert reading_grants.end(db_session, "ben", "carol")
        assert not reads(db_session, "carol", letter)

    def test_only_this_reader_and_only_this_direction(self, db_session, tribe):
        bens, carols = make_letter(db_session, "ben", "Ben"), make_letter(db_session, "carol", "Carol")
        grant(db_session, "ben", "carol")
        assert not reads(db_session, "dora", bens) and not reads(db_session, "anna", bens)
        assert not reads(db_session, "zoe", bens)
        assert not reads(db_session, "ben", carols)

    def test_it_is_not_handed_down(self, db_session, tribe):
        letter = make_letter(db_session, "ben", "Ben")
        grant(db_session, "ben", "carol")
        grant(db_session, "carol", "dora")
        assert not reads(db_session, "dora", letter)

    def test_letters_scanned_by_somebody_else(self, db_session, tribe):
        for_ben, annas = make_letter(db_session, "anna", "Für Ben"), make_letter(db_session, "anna", "Für Anna")
        recipient(db_session, for_ben, "ben")
        grant(db_session, "ben", "carol")
        assert reads(db_session, "carol", for_ben)
        assert not reads(db_session, "carol", annas)

    def test_scan_whose_owner_took_it_back(self, db_session, tribe):
        letter = make_letter(db_session, "anna", "Brief")
        recipient(db_session, letter, "ben", share=False)
        grant(db_session, "ben", "carol")
        assert not reads(db_session, "ben", letter)
        assert not reads(db_session, "carol", letter)

    def test_a_letter_somebody_passed_on_to_the_giver_stays_closed(self, db_session, tribe):
        letter = make_letter(db_session, "anna", "Weitergegeben")
        recipient(db_session, letter, "ben", reason="passed_on")
        grant(db_session, "ben", "carol")
        assert reads(db_session, "ben", letter)
        assert not reads(db_session, "carol", letter)

    def test_a_letter_the_giver_passed_on_is_still_the_givers(self, db_session, tribe):
        letter = make_letter(db_session, "ben", "Weitergegeben")
        recipient(db_session, letter, "dora", reason="passed_on")
        grant(db_session, "ben", "carol")
        assert reads(db_session, "carol", letter)

    @pytest.mark.parametrize("reason", ["addressee", "carveout", "separator_sheet", "learned_identifier"])
    def test_a_letter_for_several_people_needs_all_of_them(self, db_session, tribe, reason):
        letter = make_letter(db_session, "ben", "Beide")
        recipient(db_session, letter, "ben")
        recipient(db_session, letter, "dora", reason=reason)
        grant(db_session, "ben", "carol")
        assert not reads(db_session, "carol", letter)
        grant(db_session, "dora", "carol")
        assert reads(db_session, "carol", letter)

    def test_a_scan_for_its_owner_as_well_needs_the_owner(self, db_session, tribe):
        letter = make_letter(db_session, "anna", "Beide")
        recipient(db_session, letter, "anna")
        recipient(db_session, letter, "ben")
        grant(db_session, "ben", "carol")
        assert not reads(db_session, "carol", letter)
        grant(db_session, "anna", "carol")
        assert reads(db_session, "carol", letter)

    def test_the_scans_owner_does_not_open_letters_for_others(self, db_session, tribe):
        letter = make_letter(db_session, "anna", "Für Ben")
        recipient(db_session, letter, "ben")
        grant(db_session, "anna", "carol")
        assert not reads(db_session, "carol", letter)

    @pytest.mark.parametrize("closed", [{"is_private": True}, {"protection_level": "E"}, {"assignment_pending": True}])
    def test_closed_letters_stay_closed(self, db_session, tribe, closed):
        letter = make_letter(db_session, "ben", "Zu", **closed)
        grant(db_session, "ben", "carol")
        assert not reads(db_session, "carol", letter)

    def test_stacks_stay_closed_and_their_letters_open(self, db_session, tribe):
        stack, waiting = make_letter(db_session, "ben", "Stapel"), make_letter(db_session, "ben", "Offen")
        single = make_letter(db_session, "ben", "Einzeln")
        part = make_letter(db_session, "ben", "Teil", split_parent_id=stack)
        for file_id, state in ((waiting, "needs_review"), (single, "single")):
            db_session.add(DocumentSplitProposal(file_id=file_id, status=state, detector_version=1))
        grant(db_session, "ben", "carol")
        assert not reads(db_session, "carol", stack) and not reads(db_session, "carol", waiting)
        assert reads(db_session, "carol", part) and reads(db_session, "carol", single)

    def test_only_while_they_share_a_tribe(self, db_session, tribe):
        letter = make_letter(db_session, "ben", "Brief")
        grant(db_session, "ben", "carol")
        grant(db_session, "ben", "zoe")
        assert not reads(db_session, "zoe", letter)
        db_session.query(TribeMembership).filter_by(user_id="carol", tribe_id="sonntag").delete()
        db_session.commit()
        assert not reads(db_session, "carol", letter)

    def test_search_by_meaning_covers_the_same_letters(self, db_session, tribe):
        mine, private = make_letter(db_session, "ben", "Offen"), make_letter(db_session, "ben", "Zu", is_private=True)
        grant(db_session, "ben", "carol")
        with patch("app.api.knowledge.get_current_owner_id", return_value="carol"):
            found = _qdrant_authorization_scope(db_session, SimpleNamespace())["shared_document_ids"]
        assert mine in found and private not in found


@pytest.mark.integration
class TestApi:
    def test_allow_and_take_back(self, client, db_session, tribe):
        letter = make_letter(db_session, "ben", "Brief")
        with signed_in(client, "ben"):
            assert client.put(f"{API}/carol").json() == {"user_id": "carol", "may_read_mine": True}
            assert client.put(f"{API}/carol").status_code == 200
            listed = {one["user_id"]: one for one in client.get(API).json()}
        assert set(listed) == {"anna", "carol", "dora"}
        assert listed["carol"]["may_read_mine"] and not listed["carol"]["lets_me_read"]
        with signed_in(client, "carol"):
            assert client.get(f"/api/files/{letter}").status_code == 200
            assert client.delete(f"/api/files/{letter}").status_code == 403
            assert client.put(f"/api/files/{letter}/copies/dora").status_code == 403
        with signed_in(client, "ben"):
            assert client.delete(f"{API}/carol").json()["may_read_mine"] is False
            assert client.delete(f"{API}/carol").status_code == 200
        with signed_in(client, "carol"):
            assert client.get(f"/api/files/{letter}").status_code == 404
        events = db_session.query(AuditLog.action, AuditLog.resource_id).filter(AuditLog.action.like("reading_%"))
        assert [tuple(row) for row in events] == [("reading_allowed", "carol"), ("reading_ended", "carol")]

    @pytest.mark.parametrize("stranger", ["zoe", "nobody", "ben"])
    def test_only_other_members_of_the_own_tribe(self, client, db_session, tribe, stranger):
        with signed_in(client, "ben"):
            assert client.put(f"{API}/{stranger}").status_code == 404
        assert db_session.query(ReadingGrant).count() == 0

    def test_nobody_ends_or_gives_for_somebody_else(self, client, db_session, tribe):
        grant(db_session, "ben", "carol")
        with signed_in(client, "anna"):  # the admin
            client.delete(f"{API}/carol")
            client.put(f"{API}/dora")
        db_session.expire_all()
        rows = {(row.giver_id, row.reader_id) for row in db_session.query(ReadingGrant)}
        assert rows == {("ben", "carol"), ("anna", "dora")}

    def test_refused_for_limited_tokens_and_without_accounts(self, client, tribe, monkeypatch):
        with signed_in(client, "ben"):
            with patch("app.api.reading_grants.is_limited_token", return_value=True):
                assert client.put(f"{API}/carol").status_code == 403
            monkeypatch.setattr(settings, "multi_user_enabled", False)
            assert client.put(f"{API}/carol").status_code == 404
            assert client.get(PAGE).status_code == 404

    def test_removing_a_member_ends_it_for_good(self, client, db_session, tribe):
        for giver, reader in (("ben", "carol"), ("dora", "ben"), ("dora", "carol")):
            grant(db_session, giver, reader)
        member = db_session.query(TribeMembership).filter_by(user_id="ben", tribe_id="sonntag").one()
        with signed_in(client, "anna"):
            assert client.delete(f"/api/tribes/sonntag/members/{member.id}").status_code == 204
        db_session.expire_all()
        assert [(row.giver_id, row.reader_id) for row in db_session.query(ReadingGrant)] == [("dora", "carol")]

    def test_deleted_account_leaves_nothing(self, db_session, tribe):
        for giver, reader in (("ben", "carol"), ("dora", "ben"), ("dora", "carol")):
            grant(db_session, giver, reader)
        assert reading_grants.forget_person(db_session, "ben") == 2
        assert db_session.query(ReadingGrant).count() == 1


@pytest.mark.integration
class TestPages:
    @pytest.mark.parametrize("interface", ["next", "classic"])
    def test_page_names_both_directions(self, client, db_session, tribe, interface):
        grant(db_session, "dora", "ben")
        with signed_in(client, "ben", interface=interface):
            page = client.get(PAGE).text
        assert "Who may read your letters?" in page
        assert "/files?person=dora" in page and "/files?person=carol" not in page
        assert "Zoe" not in page

    def test_tribe_page_says_who_reads(self, client, db_session, tribe):
        grant(db_session, "ben", "carol")
        ids = {row.user_id: row.id for row in db_session.query(TribeMembership).filter_by(tribe_id="sonntag")}
        with signed_in(client, "ben"):
            carol, dora, own = (
                client.get(f"/account/tribes?person={ids[one]}").text for one in ("carol", "dora", "ben")
            )
        assert "May read all your letters" in carol and "Only sees what you share" in dora
        assert PAGE in carol and PAGE not in own

    def test_letters_lie_in_the_givers_compartment(self, client, db_session, tribe):
        make_letter(db_session, "ben", "Mietvertrag")
        grant(db_session, "ben", "carol")
        with signed_in(client, "carol"):
            assert "Mietvertrag" in client.get("/files?person=ben").text
            assert "Mietvertrag" not in client.get("/files?person=carol").text

    def test_button_allows_and_takes_back(self, client, tribe, browser):
        with signed_in(client, "ben"):
            html = client.get(PAGE).text
        calls = []

        def answer(route) -> bool:
            if API not in route.request.url:
                return False
            calls.append((route.request.method, route.request.url.rsplit("/", 1)[-1]))
            route.fulfill(json={"may_read_mine": route.request.method == "PUT"})
            return True

        page = open_page(browser, html, answer, PAGE, viewport={"width": 390, "height": 800})
        page.on("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="Allow reading: Carol").click()
        page.get_by_text("Carol may now read your letters.").wait_for()
        page.get_by_role("button", name="Take back: Carol").click()
        page.get_by_text("Taken back.").wait_for()
        assert calls == [("PUT", "carol"), ("DELETE", "carol")]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not page.problems
