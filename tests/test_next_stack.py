"""Stack page of the new interface (#1752): real page, real script, real API."""

import json
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import DocumentRecipient, DocumentSplitProposal, FileRecord, UserProfile
from app.utils.stack_letters import missing_pages
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in
from tests.test_page_turns import scan as scan_file
from tests.test_page_turns import sheet

PATH = "/files/splits"


@pytest.fixture
def multi_user(client, monkeypatch):
    """Switch accounts on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture
def tribe(db_session, multi_user):
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben", "carol": "Carol"}, admin="carol")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def make_stack(db, ranges, pages, owner="anna", title="stack", status="proposed", **fields) -> int:
    """Create a scan with a proposal; *ranges* count from 0."""
    file_id = make_letter(db, owner, title, "sonntag", **fields)
    parts = [{"start_page": first, "end_page": last} for first, last in ranges]
    db.add(
        DocumentSplitProposal(
            file_id=file_id,
            status=status,
            page_count=pages,
            part_count=len(ranges),
            detector_version=2,
            parts=json.dumps({"parts": parts, "decided_by": "ai"}),
        )
    )
    db.commit()
    return file_id


def stored(db, file_id: int) -> dict:
    """Return everything the proposal holds except the time of the change."""
    db.expire_all()
    row = db.query(DocumentSplitProposal).filter_by(file_id=file_id).one()
    return {"parts": json.loads(row.parts), "count": row.part_count, "status": row.status, "review": row.review}


def through(client):
    """Answer the page's API calls with the real app."""

    def answer(route):
        request = route.request
        if "/api/document-splits" not in request.url:
            return False
        path = request.url.split("app.test", 1)[-1]
        body = {"content": request.post_data, "headers": {"Content-Type": "application/json"}}
        reply = client.request(request.method, path, **(body if request.post_data else {}))
        route.fulfill(status=reply.status_code, body=reply.content, content_type="application/json")
        return True

    return answer


def show(client, browser, file_id: int | None = None, **options):
    html = client.get(PATH + (f"?scan={file_id}" if file_id else ""))
    assert html.status_code == 200
    assert 'id="letters"' in html.text
    options = {"viewport": {"width": 1280, "height": 800}, "reduced_motion": "reduce", **options}
    page = open_page(browser, html.text, through(client), PATH, **options)
    page.set_default_timeout(5000)
    return page


def settle(page) -> None:
    page.wait_for_function("!document.getElementById('stack').hasAttribute('aria-busy')")


@pytest.mark.integration
class TestWhoSeesWhat:
    def test_other_tribe_and_plain_member_get_no_stack(self, client, db_session, tribe):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4, title="secret-stack")
        for user in ("zoe", "ben"):
            with signed_in(client, user):
                page = client.get(f"{PATH}?scan={scan}").text
                assert "stack-data" not in page
                assert "secret-stack" not in page
                assert client.get(f"/api/document-splits/{scan}/letters").status_code in (403, 404)
                whole = {"parts": [{"start": 1, "end": 4}]}
                for method, path, body in (("PUT", "parts", whole), ("POST", "apply", whole), ("POST", "review", {})):
                    reply = client.request(method, f"/api/document-splits/{scan}/{path}", json=body)
                    assert reply.status_code in (403, 404), (user, path)
        assert stored(db_session, scan)["count"] == 2

    def test_tribe_admin_never_sees_a_private_stack(self, client, db_session, tribe):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4, is_private=True)
        with signed_in(client, "carol"):
            assert "stack-data" not in client.get(f"{PATH}?scan={scan}").text
        with signed_in(client, "anna"):
            assert "stack-data" in client.get(f"{PATH}?scan={scan}").text

    def test_newest_open_stack_comes_first_and_leads_to_the_next(self, client, db_session, tribe):
        older = make_stack(db_session, [(0, 0), (1, 1)], 2, title="older")
        newer = make_stack(db_session, [(0, 0), (1, 1)], 2, title="newer")
        with signed_in(client, "anna"):
            page = client.get(PATH).text
            assert f'"file_id": {newer}' in page
            assert f"{PATH}?scan={older}" in page
            for odd in ("abc", "0", "99999999999999999999", "%C2%B2"):
                assert f'"file_id": {newer}' in client.get(f"{PATH}?scan={odd}").text

    def test_the_stack_belongs_to_post_in_the_menu(self, client, db_session, tribe):
        with signed_in(client, "anna"):
            page = client.get(PATH).text
        assert page.count('aria-current="page"') == 1
        assert '<a href="/" aria-current="page">' in page

    def test_nothing_open(self, client, db_session, tribe):
        with signed_in(client, "anna"):
            assert "No stack is waiting." in client.get(PATH).text

    def test_classic_page_stays(self, client, db_session, tribe):
        make_stack(db_session, [(0, 0), (1, 1)], 2)
        with signed_in(client, "anna", interface="classic"):
            page = client.get(PATH).text
        assert "splitReview()" in page
        assert "stack-data" not in page


@pytest.mark.integration
class TestLetters:
    def test_letters_after_the_split(self, client, db_session, tribe):
        scan = make_stack(db_session, [(0, 1), (2, 2), (3, 3), (4, 4)], 5, status="applied")
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one()
        names = ["one.pdf", "two.pdf", "three.pdf", "four.pdf"]
        row.parts = json.dumps({**json.loads(row.parts), "ingest": {"parts": [{"name": name} for name in names]}})
        detail = {"missing_pages": 1, "runs": [{"total": 3, "numbers": [1, 3]}]}
        for name, fields in (
            ("one", {"page_completeness": "incomplete", "page_completeness_detail": json.dumps(detail)}),
            ("two", {"assignment_pending": True}),
            ("three", {"owner": "ben", "is_private": True}),
        ):
            make_letter(db_session, fields.pop("owner", "anna"), name, "sonntag", split_parent_id=scan, **fields)
        first = db_session.query(FileRecord).filter_by(original_filename="one.pdf").one()
        db_session.add(DocumentRecipient(file_id=first.id, user_id="ben", tribe_id="sonntag", reason="sheet"))
        db_session.add(DocumentRecipient(file_id=first.id, user_id="zoe", tribe_id="other", reason="sheet"))
        db_session.commit()

        with signed_in(client, "anna"):
            letters = client.get(f"/api/document-splits/{scan}/letters").json()["letters"]
        # Ben's private letter and the one that is not there yet are missing; Zoe is a stranger.
        assert [letter["part"] for letter in letters] == [0, 1]
        assert [person["name"] for person in letters[0]["people"]] == ["Anna", "Ben"]
        assert (letters[0]["missing"], letters[0]["missing_page"]) == (1, 2)
        assert letters[1]["waiting"] is True
        assert letters[1]["people"] == []
        assert letters[1]["inbox"] == "sonntag"

    @pytest.mark.parametrize(
        ("status", "detail", "expected"),
        [
            ("complete", None, (0, None)),
            ("incomplete", None, (1, None)),
            ("incomplete", "broken", (1, None)),
            ("incomplete", '{"missing_pages": 2, "runs": [{"total": 4, "numbers": [1, 2]}]}', (2, None)),
        ],
    )
    def test_missing_pages(self, status, detail, expected):
        record = FileRecord(page_completeness=status, page_completeness_detail=detail)
        assert missing_pages(record) == expected


@pytest.mark.integration
class TestChanging:
    def test_same_stored_state_as_the_classic_page(self, client, db_session, tribe, browser):
        """Cut, join, keep a page and undo, in both interfaces, on two equal scans."""
        ranges, pages = [(0, 2), (4, 5)], 6  # page 4 is left out
        new, old = (make_stack(db_session, ranges, pages, title=title) for title in ("new", "old"))
        states: dict[str, list] = {"new": [], "old": []}

        with signed_in(client, "anna"):
            page = show(client, browser, new)
            for selector in ('[data-cut="2"]', '[data-keep="4"]', '[data-join="2"]', "#stack-undo", "#stack-undo"):
                page.locator(selector).click()
                settle(page)
                states["new"].append(stored(db_session, new))
            assert page.problems == []

        with signed_in(client, "anna", interface="classic"):
            page = open_page(browser, client.get(PATH).text, through(client), PATH)
            page.evaluate(
                """() => { window.review = splitReview();
                           Object.assign(review, { $refs: {}, $nextTick: (then) => then() }); }"""
            )
            page.evaluate("review.load(true)")
            find = f"review.items.find((item) => item.file_id === {old})"
            for call in ("cut(item, 2)", "cut(item, 4)", "join(item, 2)", "undo(item)", "undo(item)"):
                page.evaluate(f"async () => {{ const item = {find}; await review.{call}; }}")
                states["old"].append(stored(db_session, old))

        assert states["new"] == states["old"]
        assert len({json.dumps(state) for state in states["new"]}) >= 3

    def test_failed_change_is_taken_back(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4)
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            page.route("**/parts", lambda route: route.fulfill(status=500, body="{}"))
            page.locator('[data-cut="2"]').click()
            page.locator("#notice", has_text="did not work").wait_for()
            assert page.locator(".letter").count() == 2
            assert page.locator("#stack-undo").is_hidden()

    def test_split_asks_first_and_then_shows_the_letters(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4)
        with signed_in(client, "anna"), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split:
            page = show(client, browser, scan)
            page.locator("#stack-done").click()
            assert "2 new documents" in page.locator("#confirm-text").inner_text()
            split.assert_not_called()
            page.locator("#confirm-yes").click()
            page.locator("h1", has_text="being separated").wait_for()
            split.assert_called_once_with(scan)
            assert stored(db_session, scan)["status"] == "applying"
            assert page.locator(".snip, .glue").count() == 0

            row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one()
            names = [{"name": "power.pdf"}, {"name": "<b>school</b>.pdf"}]
            row.parts = json.dumps({**json.loads(row.parts), "ingest": {"parts": names}})
            row.status = "applied"
            for title in ("power", "<b>school</b>"):
                make_letter(db_session, "anna", title, "sonntag", split_parent_id=scan)
            page.locator("a.caption b", has_text="<b>school</b>").wait_for(timeout=8000)

    @pytest.mark.parametrize("width", [390, 1280])
    def test_split_again(self, client, db_session, tribe, browser, tmp_path, width):
        path = scan_file(tmp_path / "stack.pdf", *(sheet() for _ in range(4)))
        files = {"original_file_path": path, "processed_file_path": path, "mime_type": "application/pdf"}
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4, status="applied", **files)
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=scan).one()
        row.parts = json.dumps({**json.loads(row.parts), "ingest": {"parts": [{"name": "a.pdf"}, {"name": "b.pdf"}]}})
        for title in ("a", "b"):
            make_letter(db_session, "anna", title, "sonntag", split_parent_id=scan)
        with signed_in(client, "anna"), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split:
            page = show(client, browser, scan, viewport={"width": width, "height": 800})
            with page.expect_request("**/start?again=true"):
                page.get_by_role("button", name="Split differently").click()
            page = open_page(
                browser, client.get(f"{PATH}?scan={scan}&cut=1").text, through(client), PATH, reduced_motion="reduce"
            )
            assert "Move the borders" in page.locator("#stack-text").inner_text()
            assert page.locator("#stack-again").is_hidden()
            page.locator('[data-cut="2"]').click()
            settle(page)
            assert stored(db_session, scan)["status"] == "applied"  # not before it is confirmed
            page.locator("#stack-done").click()
            assert "The letters you have now stay" in page.locator("#confirm-text").inner_text()
            page.locator("#confirm-yes").click()
            page.locator("h1", has_text="being separated").wait_for()
            split.assert_called_once_with(scan)
        kept = stored(db_session, scan)
        assert (kept["status"], kept["count"], len(kept["parts"]["earlier"])) == ("applying", 3, 1)

    def test_one_letter_and_back(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4)
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            page.locator("#stack-single").click()
            page.locator("h1", has_text="stays one letter").wait_for()
            assert stored(db_session, scan)["review"] == "wrong"
            page.locator("#stack-undo").click()
            page.locator(".snip").first.wait_for()
            assert stored(db_session, scan)["review"] is None

    def test_tribe_admin_approves_but_does_not_split(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4)
        with signed_in(client, "carol"):
            page = show(client, browser, scan)
            page.locator("#stack-done").click()
            page.locator("h1", has_text="Noted").wait_for()
        assert stored(db_session, scan)["review"] == "correct"
        assert stored(db_session, scan)["status"] == "proposed"


@pytest.mark.integration
class TestKeepWhole:
    def keep(self, client, scan, keep=True):
        return client.post(f"/api/document-splits/{scan}/keep-whole", json={"keep": keep})

    def kept(self, db, scan) -> bool:
        db.expire_all()
        return db.query(DocumentSplitProposal).filter_by(file_id=scan).one().keep_whole

    def test_both_the_scan_and_its_letters_are_found(self, client, db_session, tribe):
        scan = make_stack(db_session, [(0, 0), (1, 1)], 2, title="rental-folder", status="applied", ai_metadata="{}")
        letter = make_letter(db_session, "anna", "rental-letter", "sonntag", split_parent_id=scan)
        with signed_in(client, "anna"), patch("app.tasks.process_document.process_document.delay") as read:
            assert "rental-folder" not in client.get("/files").text
            assert self.keep(client, scan).json()["keep_whole"] is True
            page = client.get("/files").text
            assert "rental-folder" in page
            assert "rental-letter" in page
            assert f"/api/files/{scan}/" in client.get("/").text  # the start page shows its first page
            assert f'href="/files/splits?scan={scan}"' in client.get(f"/files/{letter}").text
            assert f'href="/files/splits?scan={scan}"' in client.get(f"/files/{scan}").text
            assert self.keep(client, scan, keep=False).status_code == 200
            assert "rental-folder" not in client.get("/files").text
        read.assert_not_called()  # it was read before it was split

    def test_a_scan_split_on_intake_is_read_once(self, client, db_session, tribe, tmp_path):
        path = tmp_path / "scan.pdf"
        path.write_bytes(b"%PDF-1.4")
        scan = make_stack(db_session, [(0, 0), (1, 1)], 2, status="applied", original_file_path=str(path))
        with signed_in(client, "anna"), patch("app.tasks.process_document.process_document.delay") as read:
            read.side_effect = OSError("broker away")
            assert self.keep(client, scan).status_code == 503
            assert self.kept(db_session, scan) is False
            read.reset_mock(side_effect=True)
            assert self.keep(client, scan).status_code == 200
            assert self.keep(client, scan).status_code == 200
        read.assert_called_once()
        assert read.call_args.args[0] == str(path)
        assert read.call_args.kwargs["file_id"] == scan
        assert read.call_args.kwargs["split_checked"] is True
        assert read.call_args.kwargs["owner_id"] == "anna"

    def test_only_owner_and_editors(self, client, db_session, tribe):
        scan = make_stack(db_session, [(0, 0), (1, 1)], 2)
        for user in ("ben", "carol", "zoe"):  # member, Tribe admin, somebody of another Tribe
            with signed_in(client, user):
                assert self.keep(client, scan).status_code in (403, 404), user
        inbox = make_stack(db_session, [(0, 0), (1, 1)], 2, title="inbox", tribe_intake=True)
        checking = make_stack(db_session, [(0, 0), (1, 1)], 2, title="checking", status="checking")
        with signed_in(client, "anna"):
            assert self.keep(client, inbox).status_code == 403
            assert self.keep(client, checking).status_code == 409
        assert not any(self.kept(db_session, one) for one in (scan, inbox, checking))

    def test_choose_it_before_the_split(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4)
        with signed_in(client, "anna"), patch("app.tasks.split_on_ingest.split_incoming_document.delay"):
            page = show(client, browser, scan)
            page.locator("#stack-keep").check()
            page.locator("#notice", has_text="folder is kept").wait_for()
            assert self.kept(db_session, scan) is True
            page.locator("#stack-done").click()
            assert "one folder" in page.locator("#confirm-text").inner_text()
            page.locator("#confirm-yes").click()
            page.locator("h1", has_text="being separated").wait_for()
            assert page.locator("#stack-keep").is_checked()
            assert page.problems == []
        assert self.kept(db_session, scan) is True

    def test_tick_stays_when_the_page_is_drawn_again(self, client, db_session, tribe, browser):
        """The answer about the people may arrive while the choice is still being stored."""
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4)
        pass_on, held = through(client), {}

        def answer(route) -> bool:
            name = route.request.url.rsplit("/", 1)[-1]
            if name not in ("people", "keep-whole"):
                return pass_on(route)
            held[name] = route
            return True

        with signed_in(client, "anna"):
            address = f"{PATH}?scan={scan}"
            page = open_page(browser, client.get(address).text, answer, address)
            page.set_default_timeout(5000)
            with page.expect_request("**/keep-whole"):
                page.locator("#stack-keep").check()
            pass_on(held["people"])
            page.wait_for_function("!document.getElementById('stack-done').disabled")
            assert page.locator("#stack-keep").is_checked()
            pass_on(held["keep-whole"])
            page.locator("#notice", has_text="folder is kept").wait_for()
            assert page.locator("#stack-keep").is_checked()
        assert self.kept(db_session, scan) is True

    def test_failed_choice_is_taken_back(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4)
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            page.route("**/keep-whole", lambda route: route.fulfill(status=500, body="{}"))
            page.locator("#stack-keep").click()
            page.locator("#notice", has_text="did not work").wait_for()
            assert not page.locator("#stack-keep").is_checked()


@pytest.mark.integration
class TestNextStackByItself:
    """A decision is confirmed where the buttons were, and the next stack opens without another tap."""

    @pytest.fixture
    def two(self, db_session, tribe):
        return [make_stack(db_session, [(0, 1), (2, 3)], 4, title=f"scan-{n}") for n in range(2)]

    def open(self, client, browser, scan, **options):
        page = show(client, browser, scan, **options)

        def follow(route):
            answer = client.get(route.request.url.split("app.test", 1)[-1])
            route.fulfill(status=answer.status_code, body=answer.content, content_type="text/html; charset=utf-8")

        page.route("**/files/splits?scan=*", follow)
        return page

    def arrive(self, page, scan) -> None:
        page.wait_for_url(f"**/files/splits?scan={scan}")
        page.locator("#stack-done").wait_for()

    def test_one_letter_and_back_from_the_next_stack(self, client, db_session, two, browser):
        older, newer = two
        with signed_in(client, "anna"):
            page = self.open(client, browser, newer)
            page.locator("#stack-single").click()
            page.locator("#stack-said", has_text="It stays one letter").wait_for()
            assert page.locator("#stack-single").is_hidden()
            assert page.locator("#stack-done").is_hidden()
            self.arrive(page, older)
            assert stored(db_session, newer)["review"] == "wrong"
            notice = page.locator("#notice")
            assert "The stack before: It stays one letter." in notice.inner_text()
            notice.locator("button").click()
            self.arrive(page, newer)
            assert stored(db_session, newer)["review"] is None
            assert page.problems == []

    def test_stacks_come_in_blocks_of_ten(self, client, db_session, tribe, browser):
        scans = [make_stack(db_session, [(0, 1), (2, 3)], 4, title=f"scan-{n}") for n in range(12)][::-1]
        with signed_in(client, "anna"):
            page = self.open(client, browser, scans[0], viewport={"width": 390, "height": 800})
            said = page.locator("#stack-progress strong")
            assert said.inner_text() == "0 of 10 done"
            page.locator("#stack-single").click()
            self.arrive(page, scans[1])
            assert said.inner_text() == "1 of 10 done"
            page.locator("#notice button").click()  # taken back: it counts no more
            self.arrive(page, scans[0])
            assert said.inner_text() == "0 of 10 done"
            for following in scans[1:10]:
                page.locator("#stack-single").click()
                self.arrive(page, following)
            assert said.inner_text() == "9 of 10 done"

            # The end of a block stays on the page until the person wants more.
            page.locator("#stack-single").click()
            page.locator("#stack-finished").wait_for()
            assert said.inner_text() == "10 of 10 done"
            page.locator("#stack-enough").wait_for()
            page.locator("#stack-undo").click()
            page.locator("#stack-single").wait_for()
            assert said.inner_text() == "9 of 10 done" and page.locator("#stack-finished").is_hidden()
            page.locator("#stack-single").click()
            page.get_by_role("link", name="Next 2").click()
            self.arrive(page, scans[10])
            assert said.inner_text() == "0 of 2 done"
            assert page.problems == []

    def test_split_goes_on_without_undo(self, client, db_session, two, browser):
        older, newer = two
        with signed_in(client, "anna"), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split:
            page = self.open(client, browser, newer)
            page.locator("#stack-done").click()
            page.locator("#confirm-yes").click()
            page.locator("#stack-said", has_text="being separated").wait_for()
            self.arrive(page, older)
            split.assert_called_once_with(newer)
            assert "being separated" in page.locator("#notice").inner_text()
            assert page.locator("#notice button").count() == 0
            assert page.problems == []

    def test_waiting_is_shown_and_a_failure_brings_the_buttons_back(self, client, db_session, two, browser):
        with signed_in(client, "anna"):
            page = self.open(client, browser, two[1], viewport={"width": 390, "height": 800})
            held = []
            page.route("**/review", held.append)
            page.locator("#stack-single").click()
            page.locator("#stack-said", has_text="Saving").wait_for()
            assert page.locator("#stack-single").is_hidden()
            held[0].fulfill(status=500, body="{}")
            page.locator("#notice", has_text="did not work").wait_for()
            assert page.locator("#stack-single").is_visible()
            assert page.locator("#stack-said").inner_text() == ""
        assert stored(db_session, two[1])["review"] is None


@pytest.mark.integration
class TestCutWhileLeafing:
    """The large view cuts and joins at the page it shows, without the way back to the overview."""

    def test_cut_join_and_go_on(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 4)], 5)
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            page.locator('[data-view="1"]').click()
            button, place = page.locator("#view-cut"), page.locator("#view-letter")
            assert button.is_hidden()  # nothing lies before the first page
            page.keyboard.press("ArrowRight")
            page.keyboard.press("ArrowRight")
            assert button.inner_text() == "Split before page 3"
            assert place.inner_text() == "Letter 1 · Pages 1–5"
            button.click()
            place.filter(has_text="Letter 2 · Pages 3–5").filter(has_text="✓").wait_for()
            assert stored(db_session, scan)["count"] == 2
            assert button.inner_text() == "Join with the letter before"
            page.keyboard.press("ArrowRight")  # the keys still turn the pages
            assert button.inner_text() == "Split before page 4"
            assert "✓" not in place.inner_text()
            page.keyboard.press("ArrowLeft")
            button.click()
            place.filter(has_text="Letter 1 · Pages 1–5").wait_for()
            assert stored(db_session, scan)["count"] == 1
            page.keyboard.press("Escape")
            assert page.evaluate("document.activeElement.dataset.view") == "1"
            assert page.problems == []

    def test_a_left_out_page_can_be_kept(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 0), (2, 2)], 3)
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            page.locator('[data-view="2"]').click()
            page.locator("#view-cut").click()
            page.locator("#view-letter", has_text="Letter 2 · Page 2").wait_for()
        assert stored(db_session, scan)["count"] == 3

    def test_failure_is_said_in_the_view(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 2)], 3)
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            page.route("**/parts", lambda route: route.fulfill(status=500, body="{}"))
            page.locator('[data-view="2"]').click()
            page.locator("#view-cut").click()
            page.locator("#view-letter", has_text="did not work").wait_for()
            assert page.locator("#view-cut").inner_text() == "Split before page 2"
        assert stored(db_session, scan)["count"] == 1

    def test_only_who_may_change_it(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 3)], 4, status="applied")
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            page.locator('[data-view="2"]').click()
            assert page.locator("#view-tools").is_hidden()

    @pytest.mark.parametrize("size", [(360, 640), (390, 800), (1280, 800)])
    def test_everything_fits_without_scrolling(self, client, db_session, tribe, browser, size):
        scan = make_stack(db_session, [(0, 37)], 38)
        with signed_in(client, "anna", "de"):
            page = show(client, browser, scan, viewport={"width": size[0], "height": size[1]})
            page.evaluate("window.ui.view(%d, 23, 38)" % scan)
            assert page.locator("#view-cut").inner_text() == "Vor Seite 23 trennen"
            box = page.locator("#view-cut").bounding_box()
        assert box["y"] + box["height"] <= size[1]
        assert box["height"] >= 44
        assert page.locator("#viewer .large").bounding_box()["height"] >= 300
        assert page.evaluate("(({scrollHeight, clientHeight}) => scrollHeight - clientHeight)(viewer)") <= 1


@pytest.mark.integration
class TestSkip:
    def test_every_open_stack_comes_round_without_a_decision(self, client, db_session, tribe, browser):
        scans = [make_stack(db_session, [(0, 0), (1, 1)], 2, title=f"scan-{n}") for n in range(3)]
        before = [stored(db_session, scan) for scan in scans]
        seen, scan = [], scans[-1]
        with signed_in(client, "anna"):
            for _ in range(4):
                seen.append(scan)
                page = show(client, browser, scan)
                skip = page.locator("#stack-skip")
                assert skip.is_visible()
                scan = int(skip.get_attribute("href").rpartition("=")[2])
        assert seen == [scans[2], scans[1], scans[0], scans[2]]
        assert [stored(db_session, one) for one in scans] == before

    def test_nothing_to_skip_to(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 0), (1, 1)], 2)
        with signed_in(client, "anna"):
            assert show(client, browser, scan).locator("#stack-skip").count() == 0


@pytest.mark.integration
class TestUse:
    def test_keyboard_and_labels(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 2), (3, 3)], 4)
        with signed_in(client, "anna"):
            page = show(client, browser, scan)
            unnamed = """[...document.querySelectorAll('#stack button, #stack a')].filter((one) =>
                !one.hidden && !(one.getAttribute('aria-label') || one.textContent).trim()).length"""
            assert page.evaluate(unnamed) == 0
            page.locator('[data-cut="2"]').focus()
            page.keyboard.press("Enter")
            settle(page)
            assert page.evaluate("document.activeElement.dataset.join") == "1"
            page.keyboard.press("Enter")
            settle(page)
            assert page.evaluate("document.activeElement.dataset.cut") == "2"
            page.locator('[data-view="4"]').press("Enter")
            page.keyboard.press("ArrowLeft")
            assert page.locator("#viewer [role=status]").inner_text() == "Page 3 of 4"
            page.keyboard.press("Escape")
            assert page.evaluate("document.activeElement.dataset.view") == "4"
        assert stored(db_session, scan)["count"] == 2

    @pytest.mark.parametrize("width", [360, 390, 900, 1280])
    def test_fits_and_has_large_targets(self, client, db_session, tribe, browser, width):
        scan = make_stack(db_session, [(0, 6), (7, 7), (9, 10)], 11)
        with signed_in(client, "anna", "de"):
            page = show(client, browser, scan, viewport={"width": width, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        small = """[...document.querySelectorAll('#stack button, #stack a')].map((one) => one.getBoundingClientRect())
            .filter((box) => box.width && (box.width < 44 || box.height < 44)).length"""
        assert page.evaluate(small) == 0

    @pytest.mark.parametrize("width", [360, 390, 430])
    def test_long_names_stay_inside_the_phone(self, client, db_session, tribe, browser, width):
        """Single pages side by side with a name in three lines pushed the page sideways."""
        make_stack(db_session, [(0, 0), (1, 1)], 2, title="next")
        scan = make_stack(db_session, [(n, n) for n in range(7)], 7)
        profile = db_session.query(UserProfile).filter_by(user_id="anna").one()
        profile.display_name = "Christiane Sonntag-Mustermann"
        db_session.commit()
        with signed_in(client, "anna", "de"):
            page = show(client, browser, scan, viewport={"width": width, "height": 800})
        beyond = """[...document.querySelectorAll('#stack *')].filter((one) =>
            one.getBoundingClientRect().right > innerWidth + 0.5).length"""
        assert page.evaluate(beyond) == 0
        assert page.evaluate("document.documentElement.scrollWidth") <= width

    def test_large_stack_loads_only_what_is_near(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(n, n + 1) for n in range(0, 200, 2)], 200)
        open_now, most, asked = 0, 0, []

        with signed_in(client, "anna"):
            html = client.get(f"{PATH}?scan={scan}").text
        waiting = []

        def hold(route):
            if "thumbnail" not in route.request.url:
                return False
            asked.append(route.request.url)
            waiting.append(route)
            return True

        page = open_page(browser, html, hold, PATH, viewport={"width": 390, "height": 844}, reduced_motion="reduce")
        assert page.locator(".sheet").count() == 200
        for _ in range(60):
            page.wait_for_timeout(20)
            open_now = len(waiting)
            most = max(most, open_now)
            for route in waiting[:]:
                waiting.remove(route)
                route.fulfill(status=404, body="")
        assert 0 < most <= 3
        assert len(asked) < 60
        assert page.problems == []


def page_picture(kind: str) -> bytes:
    """Return a scanned page as JPEG: ``print``, a ``back`` with a faint fold line, or a back with only a ``number``."""
    from io import BytesIO

    from PIL import Image, ImageDraw

    image = Image.new("L", (240, 339), 246)
    draw = ImageDraw.Draw(image)
    if kind == "print":
        for y in range(40, 220, 9):
            draw.line((30, y, 200, y), fill=60, width=2)
    elif kind == "number":
        draw.text((118, 300), "2", fill=40)
    else:
        draw.line((0, 113, 240, 113), fill=228)
    out = BytesIO()
    image.save(out, "JPEG", quality=80)
    return out.getvalue()


@pytest.mark.integration
class TestThrowPagesAway:
    KINDS = ("print", "back", "print", "back", "print", "number")

    def show(self, client, browser, scan, **options):
        api = through(client)

        def answer(route):
            if "/thumbnail" in route.request.url:
                number = int(route.request.url.split("/pages/")[1].split("/")[0])
                route.fulfill(body=page_picture(self.KINDS[number - 1]), content_type="image/jpeg")
                return True
            return api(route)

        with patch(f"{__name__}.through", return_value=answer):
            return show(client, browser, scan, **options)

    @pytest.mark.parametrize("options", [{}, {"viewport": {"width": 390, "height": 844}, "has_touch": True}])
    def test_empty_backs_go_with_one_tap_and_come_back(self, client, db_session, tribe, browser, options):
        scan = make_stack(db_session, [(0, 1), (2, 5)], 6)
        with signed_in(client, "anna"):
            page = self.show(client, browser, scan, **options)
            page.locator("#stack-blank", has_text="Throw away 2 empty pages").click()
            settle(page)
            assert stored(db_session, scan)["parts"]["dropped"] == [1, 3]
            assert not page.locator("#stack-blank").is_visible()
            assert page.locator(".leaf.dropped").count() == 2
            assert "Pages 3–6 without 4" in page.locator("#letters").inner_text()
            assert page.evaluate("document.activeElement.dataset.keep") == "2"
            page.locator('[data-keep="4"]').click()
            settle(page)
            assert stored(db_session, scan)["parts"]["dropped"] == [1]
            for expected in ([1, 3], []):
                page.locator("#stack-undo").click()
                settle(page)
                assert stored(db_session, scan)["parts"]["dropped"] == expected
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert page.problems == []

    def test_one_empty_page_and_the_question_before_the_split(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 5)], 6)
        with signed_in(client, "anna"), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as queue:
            page = self.show(client, browser, scan)
            page.locator('[data-drop="2"]').click()
            settle(page)
            page.locator("#stack-blank", has_text="Throw away the empty page").wait_for()
            page.locator("#stack-done").click()
            page.locator("#confirm-dropped", has_text="1 page goes into no letter").wait_for()
            page.locator("#confirm-yes").click()
            page.locator("h1", has_text="being separated").wait_for()
            queue.assert_called_once_with(scan)
        assert stored(db_session, scan)["parts"]["dropped"] == [1]

    def test_any_page_in_the_large_view(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 2), (3, 5)], 6)
        with signed_in(client, "anna"):
            page = self.show(client, browser, scan)
            page.locator('[data-view="3"]').click()
            page.locator("#view-drop", has_text="Throw away page 3").click()
            # The letter had only this page, so the letter is gone too.
            page.locator("#view-letter", has_text="Left out").wait_for()
            assert stored(db_session, scan)["count"] == 2
            assert not page.locator("#view-drop").is_visible()
            page.locator("#view-cut").click()
            page.locator("#view-letter", has_text="Letter 2 · Page 3").wait_for()
            assert stored(db_session, scan)["parts"]["dropped"] == []
            assert page.problems == []

    def test_one_letter_keeps_every_page(self, client, db_session, tribe, browser):
        scan = make_stack(db_session, [(0, 1), (2, 5)], 6)
        with signed_in(client, "anna"):
            page = self.show(client, browser, scan)
            page.locator("#stack-blank").click()
            settle(page)
            page.locator("#stack-single").click()
            page.locator("h1", has_text="stays one letter").wait_for()
            assert page.locator(".leaf.dropped, .bin").count() == 0
            assert not page.locator("#stack-blank").is_visible()
