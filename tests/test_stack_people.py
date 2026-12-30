"""Whom the letters of a scan are for, on the split page and after the split (#1355, #1142)."""

import json
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import DocumentRecipient, DocumentSplitProposal, FileRecord, FileShare, RecipientProfile
from app.tasks import split_on_ingest
from app.utils import pass_on
from app.utils.document_recipients import delivery_recipients
from app.utils.shelf import lies_elsewhere
from app.utils.user_scope import get_file_role
from tests.next_pages import make_letter, make_tribe, signed_in
from tests.test_next_stack import browser, make_stack, settle, show  # noqa: F401 - browser is a fixture

TO_JULIA = "Housing Ltd\nJulia Sonntag\nLong Street 3\n20000 Hamburg\n\nYour lease"
TO_CHRIS = "City Power\nChris Sonntag\nLong Street 3\n20000 Hamburg\n\nYour bill"
ENCLOSURE = "What happens next?\nThe caretaker will call you."


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"chris": "Chris Sonntag", "julia": "Julia", "emma": "Emma"}, admin="chris")
    make_tribe(db_session, "other", {"zoe": "Zoe Sonntag"}, admin="zoe")
    for tribe_id, user_id, name in (("sonntag", "julia", "Julia Sonntag"), ("other", "zoe", "Zoe Sonntag")):
        db_session.add(
            RecipientProfile(tribe_id=tribe_id, kind="person", label=user_id, user_id=user_id, names=json.dumps([name]))
        )
    db_session.commit()


@pytest.fixture
def pages(monkeypatch):
    """Set the text of the pages of every scan."""

    def write(*texts):
        monkeypatch.setattr("app.api.document_splits.source_pdf_path", lambda record: "scan.pdf")
        monkeypatch.setattr("app.api.document_splits.extract_page_texts", lambda path: list(texts))

    return write


def own_stack(db, count: int, owner: str = "chris", **fields) -> int:
    """A scan from the personal source of *owner*, one page per letter."""
    scan = make_stack(db, [(page, page) for page in range(count)], count, owner=owner, **fields)
    record = db.get(FileRecord, scan)
    record.tribe_id = db.get(FileRecord, make_letter(db, owner, f"personal-{scan}")).tribe_id
    db.commit()
    return scan


def named(answer: dict) -> list[list[str]]:
    return [[answer["people"][place]["id"] for place in page] for page in answer["pages"]]


def apply_body(*people: list[str]) -> dict:
    return {"parts": [{"start": n, "end": n, "people": who} for n, who in enumerate(people, start=1)]}


@pytest.mark.integration
class TestWhoIsNamed:
    def test_pages_name_people_of_the_own_tribe(self, client, db_session, tribe, pages):
        scan = own_stack(db_session, 4)
        pages(TO_JULIA, TO_CHRIS, ENCLOSURE, "Zoe Sonntag\nOther Street 1")
        with signed_in(client, "chris"):
            answer = client.get(f"/api/document-splits/{scan}/people").json()
        assert answer["people"][0]["id"] == "chris"  # the owner comes first
        assert {person["id"] for person in answer["people"]} == {"chris", "julia", "emma"}
        # Zoe is in another Tribe: neither listed nor recognised.
        assert named(answer) == [["julia"], ["chris"], [], []]

    def test_only_the_owner_gets_an_answer(self, client, db_session, tribe, pages):
        pages(TO_JULIA, TO_JULIA)
        scan = make_stack(db_session, [(0, 0), (1, 1)], 2, owner="julia")  # visible to the Tribe admin Chris
        with signed_in(client, "chris"):
            assert client.get(f"/api/document-splits/{scan}/people").json() == {"people": [], "pages": []}
        with signed_in(client, "zoe"):
            assert client.get(f"/api/document-splits/{scan}/people").status_code == 404

    def test_shared_intake_is_left_to_the_inbox(self, client, db_session, tribe, pages):
        pages(TO_JULIA, TO_JULIA)
        scan = own_stack(db_session, 2, tribe_intake=True, assignment_pending=True)
        with signed_in(client, "chris"):
            assert client.get(f"/api/document-splits/{scan}/people").json()["people"] == []

    def test_unreadable_scan_still_offers_the_people(self, client, db_session, tribe, monkeypatch):
        scan = own_stack(db_session, 2)
        monkeypatch.setattr("app.api.document_splits.source_pdf_path", lambda record: None)
        with signed_in(client, "chris"):
            answer = client.get(f"/api/document-splits/{scan}/people").json()
        assert len(answer["people"]) == 3
        assert answer["pages"] == []


@pytest.mark.integration
class TestSplitting:
    def test_choice_reaches_the_worker(self, client, db_session, tribe, tmp_path, monkeypatch):
        scan = own_stack(db_session, 2)
        with signed_in(client, "chris"), patch("app.tasks.split_on_ingest.split_incoming_document.delay"):
            reply = client.post(f"/api/document-splits/{scan}/apply", json=apply_body(["julia"], []))
        assert reply.status_code == 202
        assert "julia" not in reply.text  # the outbox stays internal

        monkeypatch.setattr(split_on_ingest, "_manual_source", lambda record, count: (str(tmp_path / "scan.pdf"), None))
        monkeypatch.setattr(split_on_ingest.settings, "workdir", str(tmp_path))
        (tmp_path / "scan.pdf").write_bytes(b"scan")
        files = [(str(tmp_path / name), name) for name in ("one.pdf", "two.pdf")]
        for path, _name in files:
            open(path, "wb").close()
        monkeypatch.setattr(split_on_ingest, "write_parts", lambda *args: files)
        monkeypatch.setattr(split_on_ingest, "log_task_progress", lambda *args, **kwargs: None)
        with (
            patch.object(split_on_ingest, "SessionLocal", lambda: _Shared(db_session)),
            patch("app.tasks.process_document.process_document.delay") as handed_on,
        ):
            split_on_ingest._hand_on_parts("task", scan)
        first, second = (call.kwargs for call in handed_on.call_args_list)
        assert first["addressee_ids"] == ["julia"]
        assert first["owner_id"] == "chris"
        assert "addressee_ids" not in second

    @pytest.mark.parametrize(("user", "person", "status"), [("chris", "zoe", 422), ("chris", "nobody", 422)])
    def test_strangers_are_refused(self, client, db_session, tribe, user, person, status):
        scan = own_stack(db_session, 2)
        with signed_in(client, user), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split:
            reply = client.post(f"/api/document-splits/{scan}/apply", json=apply_body([person], []))
        assert reply.status_code == status
        split.assert_not_called()
        assert db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one().status == "proposed"

    def test_editor_may_split_but_not_address(self, client, db_session, tribe):
        scan = own_stack(db_session, 2)
        db_session.add(FileShare(file_id=scan, owner_id="chris", shared_with_user_id="emma", role="editor"))
        db_session.commit()
        with signed_in(client, "emma"), patch("app.tasks.split_on_ingest.split_incoming_document.delay"):
            refused = client.post(f"/api/document-splits/{scan}/apply", json=apply_body(["julia"], []))
            assert refused.status_code == 403
            assert client.post(f"/api/document-splits/{scan}/apply", json=apply_body([], [])).status_code == 202


@pytest.mark.integration
class TestAddressing:
    def test_person_reads_it_and_gets_a_copy(self, db_session, tribe):
        letter = db_session.get(FileRecord, make_letter(db_session, "chris", "lease"))
        assert get_file_role(letter, "julia", db_session) is None
        assert pass_on.address_to(db_session, letter, ["julia", "zoe"]) == ["julia"]
        assert pass_on.address_to(db_session, letter, ["julia"]) == []  # once is enough
        assert letter.owner_id == "chris"
        assert get_file_role(letter, "julia", db_session) == "viewer"
        assert delivery_recipients(db_session, letter.id) == ["julia"]

        pass_on.take_back(db_session, letter.id, "julia")
        assert get_file_role(letter, "julia", db_session) is None
        assert delivery_recipients(db_session, letter.id) == []

    def test_letter_for_several_stays_with_the_owner_too(self, client, db_session, tribe):
        scan = own_stack(db_session, 1, status="applied")
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one()
        row.parts = json.dumps({**json.loads(row.parts), "ingest": {"parts": [{"name": "one.pdf"}]}})
        letter = db_session.get(FileRecord, make_letter(db_session, "chris", "one", split_parent_id=scan))
        assert pass_on.address_to(db_session, letter, ["chris", "julia", "emma"]) == ["julia", "emma"]
        db_session.commit()
        assert delivery_recipients(db_session, letter.id) == ["julia", "emma"]  # the owner gets the normal delivery
        assert not db_session.query(FileRecord).filter(FileRecord.id == letter.id, lies_elsewhere()).count()
        with signed_in(client, "chris"):
            letters = client.get(f"/api/document-splits/{scan}/letters").json()["letters"]
        assert {person["name"] for person in letters[0]["people"]} == {"Chris Sonntag", "Julia", "Emma"}

    def test_locked_letter_goes_to_nobody(self, db_session, tribe):
        letter = db_session.get(FileRecord, make_letter(db_session, "chris", "secret", protection_level="E"))
        assert pass_on.address_to(db_session, letter, ["julia"]) == []

    def test_split_letter_shows_its_person_instead_of_the_owner(self, client, db_session, tribe):
        scan = own_stack(db_session, 2, status="applied")
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one()
        row.parts = json.dumps(
            {**json.loads(row.parts), "ingest": {"parts": [{"name": "one.pdf"}, {"name": "two.pdf"}]}}
        )
        letter = db_session.get(FileRecord, make_letter(db_session, "chris", "one", split_parent_id=scan))
        make_letter(db_session, "chris", "two", split_parent_id=scan)
        pass_on.address_to(db_session, letter, ["julia"])
        db_session.commit()
        with signed_in(client, "chris"):
            letters = client.get(f"/api/document-splits/{scan}/letters").json()["letters"]
        assert [[person["name"] for person in one["people"]] for one in letters] == [["Julia"], ["Chris Sonntag"]]

    def test_whole_scan_as_one_letter_and_back(self, client, db_session, tribe, tmp_path):
        scan = own_stack(db_session, 2)
        done = tmp_path / "done.pdf"
        done.write_bytes(b"%PDF-")
        db_session.get(FileRecord, scan).processed_file_path = str(done)
        db_session.commit()
        url = f"/api/document-splits/{scan}/review"
        with (
            signed_in(client, "chris"),
            patch("app.tasks.send_to_all.get_user_destination_count", return_value=1),
            patch("app.tasks.send_to_all.send_to_user_destinations.delay") as sent,
        ):
            assert client.post(url, json={"review": "wrong", "people": ["zoe"]}).status_code == 422
            sent.assert_not_called()
            assert client.post(url, json={"review": "wrong", "people": ["julia"]}).status_code == 200
            sent.assert_called_once_with(str(done), "julia", scan, from_tribe=True)
            assert pass_on.addressees(db_session, scan) == ["julia"]
            client.post(url, json={"review": None})
        assert db_session.query(DocumentRecipient).filter_by(file_id=scan).count() == 0
        assert db_session.query(FileShare).filter_by(file_id=scan).count() == 0


class _Shared:
    """The session of the test for code that opens and closes its own."""

    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *_exc):
        return False


@pytest.mark.integration
class TestPage:
    def test_letters_show_their_person_and_it_can_be_changed(self, client, db_session, tribe, pages, browser):  # noqa: F811
        scan = own_stack(db_session, 3)
        pages(TO_JULIA, ENCLOSURE, TO_JULIA)
        with signed_in(client, "chris"), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split:
            page = show(client, browser, scan)
            picks = page.locator(".pick")
            picks.nth(2).wait_for()
            assert [one.strip() for one in picks.all_inner_texts()] == ["Julia"] * 3  # the enclosure as well
            assert page.locator(".folder[data-color]").count() == 3

            picks.nth(2).click()
            page.locator("#whom .choice", has_text="Chris Sonntag").click()
            page.locator("#whom .choice", has_text="Julia").click()
            page.locator("#whom-save").click()
            assert picks.nth(2).inner_text().strip() == "Chris Sonntag"

            page.locator("#stack-done").click()
            assert page.locator("#confirm-people").inner_text().split("\n") == [
                "1 letter for Chris Sonntag",
                "2 letters for Julia",
            ]
            page.locator("#confirm-yes").click()
            settle(page)
            split.assert_called_once()
            assert page.problems == []
        db_session.expire_all()
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one()
        assert json.loads(row.parts)["ingest"]["people"] == [["julia"], ["julia"], ["chris"]]

    def test_a_letter_can_be_for_several_people(self, client, db_session, tribe, pages, browser):  # noqa: F811
        scan = own_stack(db_session, 2)
        pages(TO_CHRIS, TO_JULIA)
        with signed_in(client, "chris"), patch("app.tasks.split_on_ingest.split_incoming_document.delay"):
            page = show(client, browser, scan)
            picks = page.locator(".pick")
            picks.nth(1).wait_for()
            save = page.locator("#whom-save")

            picks.nth(0).click()
            page.locator("#whom .choice", has_text="Chris Sonntag").click()
            assert save.is_disabled()  # a letter is always for somebody
            page.keyboard.press("Escape")
            assert picks.nth(0).inner_text().strip() == "Chris Sonntag"  # closing changes nothing

            picks.nth(0).click()
            page.locator("#whom .choice", has_text="Julia").click()
            page.locator("#whom .choice", has_text="Emma").click()
            save.click()
            assert picks.nth(0).inner_text().split() == ["Chris", "Sonntag", "Julia", "Emma"]

            page.locator("#stack-done").click()
            assert page.locator("#confirm-people").inner_text().split("\n") == [
                "1 letter for Chris Sonntag",
                "2 letters for Julia",
                "1 letter for Emma",
            ]
            page.locator("#confirm-yes").click()
            settle(page)
            assert page.problems == []
        db_session.expire_all()
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one()
        assert json.loads(row.parts)["ingest"]["people"] == [["chris", "julia", "emma"], ["julia"]]

    def test_mixed_stack_leaves_unnamed_letters_with_the_owner(self, client, db_session, tribe, pages, browser):  # noqa: F811
        scan = own_stack(db_session, 3)
        pages(TO_JULIA, TO_CHRIS, ENCLOSURE)
        with signed_in(client, "chris"):
            page = show(client, browser, scan)
            page.locator(".pick").nth(2).wait_for()
            names = [one.strip() for one in page.locator(".pick").all_inner_texts()]
        assert names == ["Julia", "Chris Sonntag", "Chris Sonntag"]
