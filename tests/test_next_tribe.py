"""Tribe page of the new interface and passing letters on inside the Tribe (#1756)."""

import json
import re
from datetime import datetime
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import (
    AuditLog,
    DocumentRecipient,
    FileRecord,
    FileShare,
    TribeInvitation,
    TribeMembership,
    UserIntegration,
    UserProfile,
)
from app.utils.document_recipients import delivery_recipients
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in

PATH = "/account/tribes"


@pytest.fixture
def multi_user(client, monkeypatch):
    """Switch accounts on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture
def tribe(db_session, multi_user):
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag", "carol": "Carol"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer", "yan": "Yan Sommer"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def storage(db, user_id: str, name: str, **fields) -> None:
    values = {"direction": "DESTINATION", "integration_type": "DROPBOX", "is_active": True, "config": "{}", **fields}
    db.add(UserIntegration(owner_id=user_id, name=name, **values))
    db.commit()


def member(db, user_id: str, tribe_id: str = "sonntag") -> TribeMembership:
    db.expire_all()
    return db.query(TribeMembership).filter_by(user_id=user_id, tribe_id=tribe_id).one()


def cells(html: str) -> list[str]:
    """Return the text of every compartment."""
    shelf = html.split('class="shelf tagged"', 1)[1].split("</ul>", 1)[0]
    return [" ".join(re.sub(r"<[^>]+>", " ", cell).split()) for cell in shelf.split("<li")[1:]]


def copies(client, method: str, file_id: int, user_id: str, more: str = ""):
    return client.request(method, f"/api/files/{file_id}/copies/{user_id}{more}")


def actions(db) -> list[str]:
    return [row.action for row in db.query(AuditLog).filter(AuditLog.action.like("letter_%")).order_by(AuditLog.id)]


@pytest.mark.integration
class TestPage:
    def test_admin_sees_every_compartment_with_its_storage(self, client, db_session, tribe):
        storage(db_session, "anna", "Dropbox Anna")
        storage(db_session, "ben", "OneDrive Ben")
        storage(db_session, "ben", "Archiv")
        storage(db_session, "carol", "Aus", is_active=False)
        with signed_in(client, "anna"):
            shown = cells(client.get(PATH).text)
        assert "Dropbox Anna" in shown[0] and "Anna Sonntag (you)" in shown[0]
        assert "OneDrive Ben" in shown[1] and "and 1 more" in shown[1]
        assert "DocuElevate" in shown[2] and "Aus" not in shown[2]
        assert "Free compartment" in shown[3]

    def test_member_sees_only_the_own_storage_and_cannot_invite(self, client, db_session, tribe):
        storage(db_session, "anna", "Dropbox Anna")
        storage(db_session, "ben", "OneDrive Ben")
        with signed_in(client, "ben"):
            page = client.get(PATH).text
            other = client.get(f"{PATH}?person={member(db_session, 'anna').id}").text
        assert len(cells(page)) == 3
        assert "OneDrive Ben" in page and "Dropbox Anna" not in page + other
        for control in ("invite-form", "Free compartment", "/tribe/sonntag"):
            assert control not in page + other
        assert "Your compartment" in page
        assert 'id="colors"' in page and 'id="colors"' not in other
        assert "name-form" not in other

    @pytest.mark.parametrize("query", ["?tribe=other", "?person=99999", "?invitation=1"])
    def test_foreign_tribe_or_person_in_the_address_shows_nothing_of_it(self, client, db_session, tribe, query):
        db_session.add(
            TribeInvitation(
                tenant_id=member(db_session, "zoe", "other").tenant_id,
                tribe_id="other",
                invitee_id="secret@example.com",
                role="member",
                token_hash="x" * 64,
                invited_by="zoe",
                expires_at=datetime(2999, 1, 1),
            )
        )
        db_session.commit()
        with signed_in(client, "anna"):
            page = client.get(PATH + query).text
        assert "Anna Sonntag" in page
        assert not re.search("Zoe|Yan|secret", page)

    def test_foreign_member_id_opens_no_panel(self, client, db_session, tribe):
        with signed_in(client, "anna"):
            page = client.get(f"{PATH}?person={member(db_session, 'zoe', 'other').id}").text
        assert "Zoe" not in page and "invite-form" in page

    def test_several_tribes_can_be_chosen(self, client, db_session, tribe):
        make_tribe(db_session, "verein", {"anna": "Anna Sonntag", "dora": "Dora"}, admin="dora")
        with signed_in(client, "anna"):
            first = client.get(PATH).text
            second = client.get(f"{PATH}?tribe=verein").text
        assert "tribe=verein" in first and "Dora" not in first
        assert "Dora" in second and "Ben" not in second and "invite-form" not in second

    def test_alone_without_a_shared_tribe(self, client, db_session, multi_user):
        make_letter(db_session, "solo", "Brief")
        with signed_in(client, "solo"):
            page = client.get(PATH)
        assert page.status_code == 200
        assert "You are on your own here so far." in page.text

    def test_classic_stays(self, client, db_session, tribe):
        with signed_in(client, "anna", interface="classic"):
            assert "tribeJourney" in client.get(PATH).text
        with signed_in(client, "anna"):
            assert "tribeJourney" in client.get(f"{PATH}?ui=classic").text

    def test_names_are_escaped(self, client, db_session, tribe):
        db_session.query(UserProfile).filter_by(user_id="ben").update({"display_name": "<img src=x>"})
        db_session.commit()
        storage(db_session, "ben", "<script>1</script>")
        with signed_in(client, "anna"):
            page = client.get(f"{PATH}?person={member(db_session, 'ben').id}").text
        assert "<img src=x>" not in page and "<script>1" not in page


@pytest.mark.integration
class TestPassingOn:
    def test_give_and_take_back(self, client, db_session, tribe):
        file_id = make_letter(db_session, "anna", "Stromrechnung")  # in Anna's personal Tribe
        with signed_in(client, "ben"):
            assert client.get(f"/files/{file_id}").status_code == 404
        with signed_in(client, "anna"):
            assert copies(client, "PUT", file_id, "ben").status_code == 200
            assert copies(client, "PUT", file_id, "ben").status_code == 200
            assert "Ben Sonntag" in client.get(f"/files/{file_id}").text.split('data-field="copy"')[1].split("</b>")[0]
        assert db_session.query(FileShare).count() == 1
        assert db_session.query(DocumentRecipient).count() == 0
        with signed_in(client, "ben"):
            assert "Stromrechnung" in client.get(f"/files/{file_id}").text
            assert "Stromrechnung" in client.get("/files?person=ben").text
            assert f"/files/{file_id}/pages" in client.get("/").text.replace("/api/files", "/files")
        with signed_in(client, "carol"):
            assert client.get(f"/files/{file_id}").status_code == 404
        with signed_in(client, "anna"):
            assert copies(client, "DELETE", file_id, "ben").status_code == 200
            assert copies(client, "DELETE", file_id, "ben").status_code == 200
        with signed_in(client, "ben"):
            assert client.get(f"/files/{file_id}").status_code == 404
            assert "Stromrechnung" not in client.get("/files").text
        assert actions(db_session) == ["letter_passed_on", "letter_taken_back"]

    def test_nobody_outside_the_tribe(self, client, db_session, tribe):
        file_id = make_letter(db_session, "anna", "Brief", "sonntag")
        with signed_in(client, "anna"):
            for user in ("zoe", "nobody", "anna"):
                assert copies(client, "PUT", file_id, user).status_code == 404
            assert "zoe" not in client.get(f"/files/{file_id}").text
        assert db_session.query(FileShare).count() == 0
        assert actions(db_session) == []

    def test_only_the_owner(self, client, db_session, tribe):
        file_id = make_letter(db_session, "anna", "Brief", "sonntag")
        for user, expected in (("ben", 403), ("zoe", 404)):
            with signed_in(client, user):
                assert copies(client, "PUT", file_id, "carol").status_code == expected
                assert copies(client, "DELETE", file_id, "carol").status_code == expected
                assert copies(client, "POST", file_id, "carol", "/storage").status_code == expected
        with signed_in(client, "ben"):
            assert 'data-field="copy"' not in client.get(f"/files/{file_id}").text

    @pytest.mark.parametrize(
        ("fields", "words"),
        [
            ({"is_private": True}, "This letter is private"),
            ({"protection_level": "E"}, "highest protection level"),
        ],
    )
    def test_what_must_stay_stays(self, client, db_session, tribe, fields, words):
        file_id = make_letter(db_session, "anna", "Brief", "sonntag", **fields)
        with signed_in(client, "anna"):
            assert copies(client, "PUT", file_id, "ben").status_code == 409
            page = client.get(f"/files/{file_id}").text
        assert words in page and "data-copy=" not in page
        assert db_session.query(FileShare).count() == 0

    def test_private_wins_over_an_earlier_copy(self, client, db_session, tribe):
        file_id = make_letter(db_session, "anna", "Geheim", "sonntag")
        with signed_in(client, "anna"):
            copies(client, "PUT", file_id, "ben")
        db_session.query(FileRecord).filter_by(id=file_id).update({"is_private": True})
        db_session.commit()
        with signed_in(client, "ben"):
            assert client.get(f"/files/{file_id}").status_code == 404
            assert "Geheim" not in client.get("/files").text + client.get("/").text
        with signed_in(client, "anna"):
            assert "Geheim" not in client.get("/files?person=ben").text

    def test_switched_off_with_sharing(self, client, db_session, tribe, monkeypatch):
        monkeypatch.setattr(settings, "feature_sharing", False)
        file_id = make_letter(db_session, "anna", "Brief", "sonntag")
        with signed_in(client, "anna"):
            assert copies(client, "PUT", file_id, "ben").status_code == 404
            assert 'data-field="copy"' not in client.get(f"/files/{file_id}").text

    def test_filing_for_somebody_is_a_second_step(self, client, db_session, tribe, tmp_path):
        paper = tmp_path / "letter.pdf"
        paper.write_bytes(b"%PDF-1.4")
        file_id = make_letter(db_session, "anna", "Brief", "sonntag", processed_file_path=str(paper))
        with (
            signed_in(client, "anna"),
            patch("app.tasks.send_to_all.get_user_destination_count", return_value=0) as count,
            patch("app.tasks.send_to_all.send_to_user_destinations.delay") as deliver,
        ):
            assert copies(client, "POST", file_id, "ben", "/storage").status_code == 409  # not passed on
            copies(client, "PUT", file_id, "ben")
            assert copies(client, "POST", file_id, "ben", "/storage").status_code == 409  # no storage
            deliver.assert_not_called()
            count.return_value = 1
            assert copies(client, "POST", file_id, "ben", "/storage").status_code == 202
            assert copies(client, "POST", file_id, "ben", "/storage").status_code == 202
            deliver.assert_called_once_with(str(paper), "ben", file_id)
            assert delivery_recipients(db_session, file_id) == ["ben"]
            copies(client, "DELETE", file_id, "ben")
        db_session.expire_all()
        assert delivery_recipients(db_session, file_id) == []
        assert actions(db_session) == ["letter_passed_on", "letter_filed_for_other", "letter_taken_back"]


def show(client, browser, path: str, calls: list | None = None, **options):
    """Open *path* with the real app behind it. *calls* collects every change."""

    def answer(route):
        request = route.request
        target = request.url.split("app.test", 1)[-1]
        if "/thumbnail" in target:
            return False
        if calls is not None and request.method != "GET":
            calls.append((request.method, target, json.loads(request.post_data or "null")))
        body = {"content": request.post_data, "headers": {"Content-Type": "application/json"}}
        reply = client.request(request.method, target, **(body if request.post_data else {}))
        route.fulfill(status=reply.status_code, body=reply.content, content_type=reply.headers["content-type"])
        return True

    options = {"viewport": {"width": 1280, "height": 800}, "reduced_motion": "reduce", **options}
    page = open_page(browser, client.get(path).text, answer, path, **options)
    page.route(f"https://app.test{path}", answer)  # every later answer must be fresh
    page.set_default_timeout(5000)
    return page


@pytest.mark.integration
class TestInTheBrowser:
    def test_pass_on_undo_and_take_back(self, client, db_session, tribe, browser):
        file_id = make_letter(db_session, "anna", "Brief")
        with signed_in(client, "anna"):
            page = show(client, browser, f"/files/{file_id}")
            page.locator('[data-field="copy"]').click()
            page.get_by_role("button", name="Give it to Ben Sonntag").click()
            page.get_by_text("The letter now also lies with Ben Sonntag.").wait_for()
            assert db_session.query(FileShare).count() == 1
            page.get_by_role("button", name="Take it back from Ben Sonntag").wait_for()
            page.keyboard.press("Escape")
            page.locator("#notice button").click()
            page.get_by_role("button", name="Copy for Pass on").wait_for()
            assert db_session.query(FileShare).count() == 0
            assert page.problems == []

    def test_filing_waits_for_undo(self, client, db_session, tribe, browser):
        file_id = make_letter(db_session, "anna", "Brief", "sonntag")
        calls: list = []
        with signed_in(client, "anna"):
            copies(client, "PUT", file_id, "ben")
            page = show(client, browser, f"/files/{file_id}", calls)
            page.locator('[data-field="copy"]').click()
            page.get_by_role("button", name="Also file it in the storage of Ben Sonntag").click()
            page.get_by_text("This file cannot be taken back later.").wait_for()
            page.locator("#notice button").click()
            page.wait_for_timeout(200)
        assert calls == []

    def test_colour_and_undo(self, client, db_session, tribe, browser):
        before = member(db_session, "ben").color
        with signed_in(client, "anna"):
            page = show(client, browser, f"{PATH}?person={member(db_session, 'ben').id}")
            assert page.locator(".swatch:disabled").count() == 2
            page.get_by_role("button", name="Pink").click()
            page.get_by_text("Saved.").wait_for()
            assert member(db_session, "ben").color == "rose"
            assert page.locator('.shelf .cell[data-color="rose"]').count() == 1
            page.locator("#notice button").click()
            page.get_by_text("Taken back").wait_for()
            assert member(db_session, "ben").color == before
            assert page.problems == []

    def test_own_name(self, client, db_session, tribe, browser):
        with signed_in(client, "ben"):
            page = show(client, browser, PATH)
            page.get_by_label("Name").fill("Benni")
            page.get_by_role("button", name="Save").click()
            page.get_by_text("Saved.").wait_for()
            assert page.locator(".shelf").get_by_text("Benni (you)").count() == 1

    def test_invite_and_withdraw(self, client, db_session, tribe, browser):
        with signed_in(client, "anna"), patch("app.api.tribes._send_invitation_mail", return_value=False):
            page = show(client, browser, PATH)
            page.get_by_label("Email address").fill("nobody")
            page.get_by_role("button", name="Invite", exact=True).click()
            page.get_by_text("Please enter an email address.").wait_for()
            page.get_by_label("Email address").fill("oma@example.com")
            page.get_by_role("button", name="Invite", exact=True).click()
            page.get_by_text("Give this link to oma@example.com yourself.").wait_for()
            assert re.search(r"/invite/.{30,}", page.get_by_label("Invitation link").input_value())
            assert page.locator(".waiting").count() == 1
            invitation = db_session.query(TribeInvitation).one()
            page = show(client, browser, f"{PATH}?invitation={invitation.id}")
            page.get_by_role("button", name="Withdraw invitation").click()
            page.get_by_text("The invitation has been withdrawn.").wait_for()
        db_session.expire_all()
        assert db_session.query(TribeInvitation).one().revoked_at is not None

    def test_old_invitation_link_goes_to_the_classic_page(self, client, db_session, tribe, browser):
        with signed_in(client, "anna"):
            page = show(client, browser, PATH)
            page.evaluate("location.hash = '#invite=abc'")
            with page.expect_navigation(url=re.compile(r"ui=classic#invite=abc")):
                page.reload(wait_until="commit")

    @pytest.mark.parametrize("width", [320, 390, 768, 1280])
    def test_fits_and_controls_are_large_enough(self, client, db_session, tribe, browser, width):
        storage(db_session, "anna", "Dropbox /Post/Anna und noch ein sehr langer Name")
        file_id = make_letter(db_session, "anna", "Brief", "sonntag")
        with signed_in(client, "anna", "de"):
            pages = [f"{PATH}?person={member(db_session, 'anna').id}", PATH, f"/files/{file_id}"]
            for path in pages:
                page = show(client, browser, path, viewport={"width": width, "height": 800})
                if "/files/" in path:
                    page.locator('[data-field="copy"]').click()
                assert page.evaluate("document.documentElement.scrollWidth") <= width, path
                small = page.evaluate(
                    """() => [...document.querySelectorAll('main a, main button, main input, dialog[open] button')]
                      .filter((one) => one.offsetParent && (one.offsetHeight < 44 || one.offsetWidth < 44))
                      .map((one) => one.outerHTML.slice(0, 90))"""
                )
                assert small == [], path
