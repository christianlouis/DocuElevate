"""Split a document from its own page, also when no check took it for a stack."""

import json
from unittest.mock import patch

import pytest
from pypdf import PdfWriter

from app.config import settings
from app.models import DocumentSplitProposal, FileProcessingStep, FileRecord, FileShare
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in

WHOLE = [{"start": 1, "end": 3}]
BUTTON = "data-split-document="


@pytest.fixture
def people(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def document(db, folder, pages: int = 3, title: str = "lease", **fields) -> int:
    path = folder / f"{title}.pdf"
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    writer.write(path)
    known = {"processed_file_path": str(path), "mime_type": "application/pdf", "ai_metadata": "{}"}
    return make_letter(db, "anna", title, "sonntag", **{**known, **fields})


def propose(db, file_id: int, ranges, status: str = "single", pages: int = 3, **fields) -> None:
    parts = [{"start_page": first, "end_page": last} for first, last in ranges]
    data = json.dumps({"parts": parts}) if parts else None
    db.add(
        DocumentSplitProposal(
            file_id=file_id, status=status, page_count=pages, detector_version=2, parts=data, **fields
        )
    )
    db.commit()


def row_of(db, file_id: int) -> DocumentSplitProposal:
    db.expire_all()
    return db.query(DocumentSplitProposal).filter_by(file_id=file_id).one()


def start(client, file_id: int):
    return client.post(f"/api/document-splits/{file_id}/start")


def item(client, file_id: int) -> dict:
    return client.get(f"/api/document-splits/{file_id}").json()


@pytest.mark.integration
class TestStart:
    def test_a_document_nobody_checked(self, client, db_session, people, tmp_path):
        file_id = document(db_session, tmp_path)
        with signed_in(client, "anna"):
            answer = start(client, file_id)
            assert answer.json()["path"] == f"/files/splits?scan={file_id}&cut=1"
            assert start(client, file_id).status_code == 200  # a second tap
            assert item(client, file_id)["parts"] == WHOLE
            assert client.get("/api/document-splits").json()["total"] == 0  # no question for anybody
            row = row_of(db_session, file_id)
            assert (row.status, row.detector_version) == ("single", 0)

    def test_a_page_taken_for_blank_is_not_lost(self, client, db_session, people, tmp_path):
        """A lease with the flyer of a butcher behind it: the check saw one letter and left out the back page."""
        file_id = document(db_session, tmp_path)
        propose(db_session, file_id, [(0, 1)])
        with signed_in(client, "anna"):
            start(client, file_id)
            assert item(client, file_id)["parts"] == WHOLE
            cut = {"parts": [{"start": 1, "end": 1}, {"start": 2, "end": 3}]}
            assert client.put(f"/api/document-splits/{file_id}/parts", json=cut).json()["status"] == "proposed"
            client.put(f"/api/document-splits/{file_id}/parts", json={"parts": WHOLE})
            assert client.get("/api/document-splits").json()["total"] == 0  # taken back, so it is no open question

    @pytest.mark.parametrize("status", ["skipped", "error"])
    def test_a_check_that_failed_is_no_obstacle(self, client, db_session, people, tmp_path, status):
        file_id = document(db_session, tmp_path)
        propose(db_session, file_id, [], status, pages=None)
        with signed_in(client, "anna"):
            start(client, file_id)
            assert item(client, file_id)["parts"] == WHOLE

    def test_a_separator_sheet_stays_out(self, client, db_session, people, tmp_path):
        file_id = document(db_session, tmp_path)
        propose(db_session, file_id, [(1, 2)], detail="separator_codes")
        with signed_in(client, "anna"):
            start(client, file_id)
            assert item(client, file_id)["parts"] == [{"start": 2, "end": 3}]

    @pytest.mark.parametrize("status", ["proposed", "needs_review", "applied"])
    def test_what_is_known_already_stays(self, client, db_session, people, tmp_path, status):
        file_id = document(db_session, tmp_path)
        propose(db_session, file_id, [(0, 0), (1, 2)], status, review="wrong")
        before = row_of(db_session, file_id).parts
        with signed_in(client, "anna"):
            assert start(client, file_id).status_code == 200
        row = row_of(db_session, file_id)
        assert (row.parts, row.status, row.review) == (before, status, "wrong")

    def test_refusals_say_why(self, client, db_session, people, tmp_path):
        single = document(db_session, tmp_path, pages=1, title="single")
        gone = document(db_session, tmp_path, title="gone", processed_file_path=None)
        busy = document(db_session, tmp_path, title="busy")
        db_session.add(FileProcessingStep(file_id=busy, step_name="process_with_ocr", status="in_progress"))
        db_session.commit()
        with signed_in(client, "anna"):
            for file_id, words in ((single, "only one page"), (gone, "no PDF"), (busy, "being processed")):
                answer = start(client, file_id)
                assert answer.status_code == 409 and words in answer.json()["detail"], answer.text
        assert db_session.query(DocumentSplitProposal).count() == 0

    def test_only_owner_and_editors(self, client, db_session, people, tmp_path):
        file_id = document(db_session, tmp_path)
        for user, expected in (("ben", 403), ("zoe", 404)):  # ben is admin of the Tribe
            with signed_in(client, user):
                assert start(client, file_id).status_code == expected
        assert db_session.query(DocumentSplitProposal).count() == 0
        db_session.add(FileShare(file_id=file_id, owner_id="anna", shared_with_user_id="ben", role="editor"))
        db_session.commit()
        with signed_in(client, "ben"):
            assert start(client, file_id).status_code == 200


@pytest.mark.integration
class TestButton:
    @pytest.mark.parametrize("interface", ["next", "classic"])
    def test_on_the_page_of_the_document(self, client, db_session, people, tmp_path, interface):
        file_id = document(db_session, tmp_path)
        for user, there in (("anna", True), ("ben", False)):
            with signed_in(client, user, interface=interface):
                html = client.get(f"/files/{file_id}").text
                assert (BUTTON in html) is there
                assert "js/split-document.js" in html or not there

    def test_not_where_it_cannot_help(self, client, db_session, people, tmp_path):
        one = document(db_session, tmp_path, title="one", page_completeness_detail=json.dumps({"page_count": 1}))
        split = document(db_session, tmp_path, title="split")
        propose(db_session, split, [(0, 0), (1, 2)], "applied")
        picture = document(db_session, tmp_path, title="p", processed_file_path=None, mime_type="image/png")
        with signed_in(client, "anna"):
            for file_id in (one, split, picture):
                assert BUTTON not in client.get(f"/files/{file_id}").text


@pytest.mark.integration
class TestInTheBrowser:
    """Real pages, real scripts, real API."""

    def show(self, client, browser, path: str, **options):
        def answer(route):
            request = route.request
            if "/api/document-splits" not in request.url:
                return False
            body = {"content": request.post_data, "headers": {"Content-Type": "application/json"}}
            reply = client.request(
                request.method, request.url.split("app.test", 1)[-1], **(body if request.post_data else {})
            )
            route.fulfill(status=reply.status_code, body=reply.content, content_type="application/json")
            return True

        options = {"viewport": {"width": 1280, "height": 800}, "reduced_motion": "reduce", **options}
        page = open_page(browser, client.get(path).text, answer, path, **options)
        page.set_default_timeout(5000)
        return page

    @pytest.mark.parametrize("width", [390, 1280])
    def test_cut_and_split(self, client, db_session, people, tmp_path, browser, width):
        file_id = document(db_session, tmp_path)
        make_other = document(db_session, tmp_path, title="other")
        propose(db_session, make_other, [(0, 0), (1, 2)], "proposed")
        size = {"viewport": {"width": width, "height": 800}}
        with signed_in(client, "anna"), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split:
            letter = self.show(client, browser, f"/files/{file_id}", **size)
            with letter.expect_request("**/start"):
                letter.locator("[data-split-document]").click()
            letter.wait_for_url("**/files/splits?scan=*")

            page = self.show(client, browser, f"/files/splits?scan={file_id}&cut=1", **size)
            page.locator("h1", has_text="Where does the next letter begin?").wait_for()
            for hidden in ("#stack-done", "#stack-single", "#stack-next", "#stack-open"):
                assert page.locator(hidden).is_hidden()
            assert page.locator("#stack-skip").count() == 0
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator('[data-cut="2"]').click()
            done = page.locator("#stack-done")
            done.wait_for()
            assert done.inner_text() == "Split into 2 letters"
            split.assert_not_called()
            page.wait_for_function("!document.getElementById('stack').hasAttribute('aria-busy')")
            done.click()
            page.locator("#confirm-yes").click()
            page.locator("h1", has_text="being separated").wait_for()
            split.assert_called_once_with(file_id)
            row = row_of(db_session, file_id)
            assert [part["start_page"] for part in json.loads(row.parts)["parts"]] == [0, 1]
            assert page.locator("#stack-open").is_hidden()  # the letters have not been read yet

            names = [{"name": "one.pdf"}, {"name": "two.pdf"}]
            row.parts = json.dumps({**json.loads(row.parts), "ingest": {"parts": names}})
            row.status = "applied"
            for title in ("one", "two"):
                make_letter(db_session, "anna", title, "sonntag", split_parent_id=file_id)
            old = page.locator("#stack-open")
            old.wait_for(timeout=9000)
            assert "old version" in old.inner_text() and old.get_attribute("href") == f"/files/{file_id}"
            assert db_session.get(FileRecord, file_id).deleted_at is None

    def test_cancel_leaves_no_question(self, client, db_session, people, tmp_path, browser):
        file_id = document(db_session, tmp_path)
        with signed_in(client, "anna"):
            start(client, file_id)
            page = self.show(client, browser, f"/files/splits?scan={file_id}&cut=1")
            page.locator('[data-cut="3"]').click()
            page.wait_for_function("!document.getElementById('stack').hasAttribute('aria-busy')")
            page.locator("#stack-cancel").click()
            page.wait_for_url(f"**/files/{file_id}")
            assert client.get("/api/document-splits").json()["total"] == 0

    def test_a_refusal_is_shown(self, client, db_session, people, tmp_path, browser):
        file_id = document(db_session, tmp_path, pages=1)
        with signed_in(client, "anna"):
            page = self.show(client, browser, f"/files/{file_id}")
            page.locator("[data-split-document]").click()
            page.locator("[data-split-error]", has_text="only one page").wait_for()

    def test_classic_page_opens_the_document(self, client, db_session, people, tmp_path, browser):
        file_id = document(db_session, tmp_path)
        with signed_in(client, "anna", interface="classic"):
            start(client, file_id)
            page = self.show(client, browser, f"/files/splits?scan={file_id}&cut=1")
            page.locator(f'a[href="/files/{file_id}"]').first.wait_for()
