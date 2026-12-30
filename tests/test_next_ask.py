"""Question page of the new interface (#1753): real page, real script, real API."""

import json
import re
import shutil
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models import AttentionItem, FileRecord, RecipientProfile, TribeMembership
from app.utils.letter_questions import find_on_first_page
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in

PATH = "/attention/ask"
needs_poppler = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="poppler-utils is not installed")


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
    make_tribe(db_session, "other", {"anna": "Anna Sonntag", "zoe": "Zoe Sommer"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def ask_who(db, title: str, text: str = "", tribe_id: str = "sonntag", **fields) -> int:
    """Create a letter of the shared intake that waits for a person."""
    file_id = make_letter(
        db,
        "anna",
        title,
        tribe_id,
        tribe_intake=True,
        assignment_pending=True,
        is_private=True,
        ocr_text=text,
        **fields,
    )
    db.add(
        AttentionItem(
            kind="assign_person",
            owner_id="anna",
            tribe_id=tribe_id,
            file_id=file_id,
            question="?",
            options="[]",
            answerable_by='"tribe_admin"',
        )
    )
    db.commit()
    return file_id


def ask_page(db, title: str, owner: str = "anna", numbers=(1, 3), total: int = 3, **fields) -> int:
    """Create a letter that lacks a page."""
    missing = total - len(numbers)
    detail = {
        "page_count": len(numbers),
        "missing_pages": missing,
        "runs": [{"total": total, "numbers": list(numbers)}],
    }
    fields = {"page_completeness": "incomplete", "page_completeness_detail": json.dumps(detail), **fields}
    return make_letter(db, owner, title, "sonntag", **fields)


def data(html: str) -> dict:
    return json.loads(re.search(r'id="ask-data">(.*?)</script>', html, re.S)[1])


def questions(client) -> list[dict]:
    return data(client.get(PATH).text)["questions"]


def record(db, file_id: int) -> FileRecord:
    db.expire_all()
    return db.get(FileRecord, file_id)


def show(client, browser, calls: list | None = None, status: int | None = None, **options):
    """Open the page with the real API behind it; *status* makes every change fail instead."""

    def answer(route):
        request = route.request
        if "/api/" not in request.url or "thumbnail" in request.url:
            return False
        if calls is not None and request.method == "POST":
            calls.append(request.url.split("app.test", 1)[-1])
        if status and request.method == "POST":
            route.fulfill(status=status, body="{}", content_type="application/json")
            return True
        body = {"content": request.post_data, "headers": {"Content-Type": "application/json"}}
        path = request.url.split("app.test", 1)[-1]
        reply = client.request(request.method, path, **(body if request.post_data else {}))
        route.fulfill(status=reply.status_code, body=reply.content, content_type="application/json")
        return True

    options = {"viewport": {"width": 1280, "height": 800}, "reduced_motion": "reduce", **options}
    page = open_page(browser, client.get(PATH).text, answer, PATH, **options)
    page.set_default_timeout(5000)
    return page


@pytest.mark.integration
class TestQuestions:
    def test_only_people_of_the_letters_own_tribe(self, client, db_session, tribe):
        ask_who(db_session, "letter", "An Zoe Sommer und Ben Sonntag")
        with signed_in(client, "anna"):
            page = client.get(PATH).text
            [question] = data(page)["questions"]
        assert [person["name"] for person in question["likely"]] == ["Ben Sonntag"]
        assert {person["id"] for person in question["members"]} == {"anna", "ben", "carol"}
        assert "zoe" not in page.lower()

    def test_nobody_is_likely(self, client, db_session, tribe):
        ask_who(db_session, "letter", "Sehr geehrte Damen und Herren, Anna")
        with signed_in(client, "anna"):
            [question] = questions(client)
        assert question["likely"] == []
        assert len(question["members"]) == 3

    def test_profile_and_reason_without_the_number_itself(self, client, db_session, tribe):
        db_session.add(
            RecipientProfile(tribe_id="sonntag", user_id="carol", label="Carol", identifiers='["K-12345678"]')
        )
        db_session.add(RecipientProfile(tribe_id="other", user_id="zoe", label="Zoe", names='["Musterstrom"]'))
        ask_who(db_session, "letter", "Musterstrom, Kundennummer K-12345678")
        with signed_in(client, "anna"):
            page = client.get(PATH).text
        [question] = data(page)["questions"]
        assert [person["id"] for person in question["likely"]] == ["carol"]
        assert question["reasons"] == [{"signal": "identifier", "value": "", "name": "Carol"}]
        assert "12345678" not in page

    def test_other_users_get_no_question(self, client, db_session, tribe):
        letter = ask_who(db_session, "secret-letter", "Ben Sonntag")
        gap = ask_page(db_session, "secret-gap")
        for user in ("ben", "zoe"):
            with signed_in(client, user):
                page = client.get(PATH).text
                assert data(page)["questions"] == []
                assert "secret" not in page
                assert client.get(f"/api/attention/letters/{letter}/mark").status_code == 404
                assert client.post(f"/api/attention/missing-page/{gap}/keep").status_code == 404
        assert db_session.query(AttentionItem).filter_by(kind="missing_page").count() == 0

    def test_which_letters_lack_a_page(self, client, db_session, tribe):
        old = datetime.now(timezone.utc) - timedelta(days=90)
        ask_page(db_session, "old", created_at=old)
        ask_page(db_session, "replaced", superseded_by_id=ask_page(db_session, "new"))
        ask_page(db_session, "whole", page_completeness="complete")
        with signed_in(client, "anna"):
            assert [question["title"] for question in questions(client)] == ["new"]
            start = client.get("/").text
            assert "A page is missing" in start
            assert f"{PATH}?kind=page" in start

    def test_classic_goes_to_the_start_page(self, client, db_session, tribe):
        ask_who(db_session, "letter")
        with signed_in(client, "anna", interface="classic"):
            reply = client.get(PATH, follow_redirects=False)
        assert (reply.status_code, reply.headers["location"]) == (302, "/")


@pytest.mark.unit
class TestMark:
    @pytest.fixture
    def letter(self, tmp_path):
        from fpdf import FPDF

        pdf = FPDF(unit="pt", format=(400, 800))
        pdf.set_font("Helvetica", size=20)
        pdf.add_page()
        pdf.text(40, 200, "Frau Anna Sonntag")
        path = tmp_path / "letter.pdf"
        pdf.output(str(path))
        return str(path)

    @needs_poppler
    def test_place_of_a_name(self, letter):
        place = find_on_first_page(letter, "anna sonntag")
        assert 18 < place["left"] < 26
        assert 21 < place["top"] < 25
        assert place["width"] > 20

    def test_nothing_to_find(self, letter, tmp_path):
        assert find_on_first_page(letter, "Ben Sonntag") is None
        assert find_on_first_page(letter, " , ") is None
        assert find_on_first_page(str(tmp_path / "none.pdf"), "Anna") is None

    @needs_poppler
    def test_through_the_api(self, client, db_session, tribe, letter):
        file_id = ask_who(db_session, "letter", "Frau Anna Sonntag", processed_file_path=letter)
        with signed_in(client, "anna"):
            assert client.get(f"/api/attention/letters/{file_id}/mark").json()["width"] > 20


@pytest.mark.integration
class TestAnswering:
    def test_both_questions_the_next_one_and_undo(self, client, db_session, tribe, browser):
        letter, gap = ask_who(db_session, "letter", "Ben Sonntag"), ask_page(db_session, "bill")
        calls: list[str] = []
        with signed_in(client, "anna"):
            page = show(client, browser, calls)
            assert page.locator("h1:visible").inner_text() == "Who is this letter for?"
            assert "“Ben Sonntag”" in page.locator("#ask-body p").first.inner_text()
            assert page.locator("#ask-progress strong").inner_text() == "0 of 2 done"

            page.locator(".word", has_text="Ben Sonntag").click()
            assert page.locator("h1:visible").inner_text() == "Page 2 is missing."
            assert page.locator("#ask-progress strong").inner_text() == "1 of 2 done"
            assert calls == []  # nothing has left yet, so nothing has to be fetched back
            page.locator("#notice button").click()
            assert page.locator("h1:visible").inner_text() == "Who is this letter for?"
            page.wait_for_timeout(50)
            assert calls == []
            assert record(db_session, letter).assignment_pending is True

            page.locator(".word", has_text="Ben Sonntag").click()
            page.locator(".word", has_text="Leave it").click()  # sends the answer before
            page.locator("#ask-end").wait_for()
            page.wait_for_function("!document.querySelector('#ask:not([hidden])')")
            page.locator("#notice button").click()
            assert page.locator("h1:visible").inner_text() == "Page 2 is missing."
            page.locator(".word", has_text="Leave it").click()
            page.evaluate("window.ui.notice('')")  # the time is over
            page.wait_for_timeout(300)
            assert page.problems == []
            assert questions(client) == []
        assert calls == [f"/api/tribes/sonntag/inbox/{letter}/assign", f"/api/attention/missing-page/{gap}/keep"]
        assert (record(db_session, letter).owner_id, record(db_session, letter).assignment_pending) == ("ben", False)

    def test_a_link_waits_until_the_answer_has_arrived(self, client, db_session, tribe, browser):
        letter = ask_who(db_session, "letter", "Ben Sonntag")
        with signed_in(client, "anna"):
            page = show(client, browser)
            page.locator(".word").first.click()
            page.locator("#ask-end a").click()
            page.wait_for_url("https://app.test/")
        assert record(db_session, letter).owner_id == "ben"

    def test_failed_answer_brings_its_question_back(self, client, db_session, tribe, browser):
        ask_who(db_session, "letter", "Ben Sonntag")
        with signed_in(client, "anna"):
            page = show(client, browser, status=500)
            page.locator(".word").first.click()
            page.locator("#ask-end a").click()
            page.locator(".word", has_text="Ben Sonntag").wait_for()
            assert "did not work" in page.locator("#notice").inner_text()
            assert page.url.endswith(PATH)

    def test_choice_stays_with_its_letter_when_another_question_returns(self, client, db_session, tribe, browser):
        """The first answer fails while the dialog for the second letter is open."""
        second = ask_who(db_session, "second", "Ben Sonntag")
        first = ask_who(db_session, "first", "Ben Sonntag")
        calls: list[str] = []
        with signed_in(client, "anna"):
            page = show(client, browser, calls, status=500)
            page.locator(".word").first.click()
            page.locator(".inline").click()
            page.evaluate("window.ui.notice('')")
            page.wait_for_function("document.querySelector('#ask-progress strong').textContent.startsWith('0')")
            page.locator("#others input[value=carol]").check()
            page.locator("#others .primary").click()
            page.evaluate("window.ui.notice('')")
            page.wait_for_timeout(100)
        assert calls == [f"/api/tribes/sonntag/inbox/{file_id}/assign" for file_id in (first, second)]

    def test_several_people_and_the_whole_tribe(self, client, db_session, tribe, browser):
        ids = [ask_who(db_session, title) for title in ("one", "two")]
        with signed_in(client, "anna"):
            page = show(client, browser)
            page.locator(".inline").click()
            page.locator("#others input[value=carol]").check()
            page.locator("#others input[value=ben]").check()
            page.locator("#others .primary").click()
            page.locator(".inline").click()
            page.locator("#others-all").click()
            page.locator("#ask-end a").click()
            page.wait_for_url("https://app.test/")
        assert record(db_session, ids[1]).owner_id == "carol"  # the first one chosen
        assert record(db_session, ids[0]).is_private is False
        assert not record(db_session, ids[0]).assignment_pending

    def test_answer_goes_out_when_the_page_is_closed(self, client, db_session, tribe, browser):
        ask_who(db_session, "letter", "Ben Sonntag")
        calls: list[str] = []
        with signed_in(client, "anna"):
            page = show(client, browser, calls)
            page.locator(".word").first.click()
            page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
            page.wait_for_timeout(200)
        assert len(calls) == 1

    def test_ten_questions_make_a_block(self, client, db_session, tribe, browser):
        for number in range(12):
            ask_who(db_session, f"letter {number}")
        with signed_in(client, "anna"):
            page = show(client, browser)
            for _ in range(10):
                assert not page.locator("#ask-more").is_visible()
                page.locator(".word").first.click()
            assert page.locator("#ask-next").inner_text() == "Next 2"
            assert page.locator("#notice button").is_visible()
            page.locator("#notice button").click()
            assert page.locator("#ask-progress strong").inner_text() == "9 of 10 done"


@pytest.mark.integration
@pytest.mark.parametrize("width", [360, 390, 900, 1280])
def test_long_names_and_many_people_fit(client, db_session, tribe, browser, width):
    people = {f"p{n}": name for n, name in enumerate(["Maximiliane von Hohenstein", "Jo", "Ute", "Emil", "Lars"])}
    for user_id, name in people.items():
        make_tribe(db_session, f"own-{user_id}", {user_id: name})
        db_session.add(TribeMembership(tenant_id="default", tribe_id="sonntag", user_id=user_id, role="member"))
    db_session.commit()
    ask_who(db_session, "letter", "Maximiliane von Hohenstein")
    ask_who(db_session, "nobody")
    ask_page(db_session, "bill")
    small = """[...document.querySelectorAll('#ask button, #ask a')].map((one) => one.getBoundingClientRect())
        .filter((box) => box.width && (box.width < 44 || box.height < 44)).length"""
    with signed_in(client, "anna", "de"):
        page = show(client, browser, viewport={"width": width, "height": 800})
        for _ in range(3):
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            assert page.evaluate(small) == 0
            page.locator(".word").last.click()
            covered = """() => { const strip = document.getElementById('notice').getBoundingClientRect();
                return [...document.querySelectorAll('.word, .inline')].some((one) => {
                    const box = one.getBoundingClientRect();
                    return box.top < strip.bottom && box.bottom > strip.top
                        && box.left < strip.right && box.right > strip.left; }); }"""
            assert not page.evaluate(covered)
    assert page.problems == []
