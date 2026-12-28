"""Search page of the new interface (#1757): what is found, for whom, and how it looks."""

import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import AttentionItem, DocumentFact, DocumentRecipient, DocumentSplitProposal
from app.utils.money import parse_money, plain_money
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in


@pytest.fixture
def multi_user(client, monkeypatch):
    """Switch accounts on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "enable_search", False)


@pytest.fixture
def tribe(db_session, multi_user):
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer", "yan": "Yan Sommer"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def letter(db, title: str, owner: str = "anna", tribe_id: str = "sonntag", sender: str = "", **fields) -> int:
    metadata = {"title": title, "absender": sender}
    return make_letter(db, owner, title, tribe_id, ai_metadata=json.dumps(metadata), **fields)


def titles(html: str) -> list[str]:
    return re.findall(r"data-picture-of.*?<strong>(.*?)</strong>", html, re.S)


def found(client, **query) -> list[str]:
    answer = client.get("/files", params=query)
    assert 'id="results"' in answer.text
    return titles(answer.text)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("typed", "money"),
    [
        ("84,20", (8420, "EUR")),
        ("84.2 €", (8420, "EUR")),
        ("1.234,56", (123456, "EUR")),
        ("USD 1,234.56", (123456, "USD")),
        ("1.234", (123400, "EUR")),
        ("12", (1200, "EUR")),
        ("0,05", (5, "EUR")),
        ("", None),
        ("Rechnung", None),
        ("12-34", None),
        ("1,2,3", None),
        ("99999999999999", None),
        ("0" * 5000, None),
    ],
)
def test_amounts_as_people_type_them(typed, money):
    assert parse_money(typed) == money
    if money:
        assert parse_money(plain_money(*money)) == money


@pytest.mark.integration
class TestWhatIsFound:
    def test_title_sender_amount_person_and_text(self, client, db_session, tribe):
        power = letter(db_session, "Abschlag Strom", sender="Stadtwerke Köln", ocr_text="Zählerstand 4711")
        letter(db_session, "Zeugnis", owner="ben", sender="Schule")
        db_session.add(
            DocumentFact(file_id=power, kind="payment_due", label="Strom", amount_cents=8420, currency="EUR")
        )
        db_session.commit()
        with signed_in(client, "anna"):
            assert found(client) == ["Zeugnis", "Abschlag Strom"]
            for search in ("strom", "stadtwerke", "KÖLN", "84,20", "84,20 €", "strom anna", "4711", "köln strom"):
                assert found(client, search=search) == ["Abschlag Strom"], search
            assert found(client, search="ben") == ["Zeugnis"]
            assert found(client, search="strom ben") == []
            assert found(client, search="100%") == []
            assert found(client, search="title") == []  # the name of a stored field is not its content

    def test_full_text_only_adds_what_the_user_may_see(self, client, db_session, tribe, monkeypatch):
        monkeypatch.setattr(settings, "enable_search", True)
        mine = letter(db_session, "Mietvertrag")
        hidden = letter(db_session, "Kündigung", owner="ben", is_private=True)
        foreign = letter(db_session, "Fremd", owner="zoe", tribe_id="other")
        hits = {"results": [{"file_id": one} for one in (mine, hidden, foreign)]}
        with signed_in(client, "anna"), patch("app.utils.file_queries.search_documents", return_value=hits) as index:
            assert found(client, search="kaution") == ["Mietvertrag"]
        assert index.call_args.kwargs["file_ids"] == [mine]

    def test_other_people_and_other_tribes(self, client, db_session, tribe):
        letter(db_session, "Annas Brief")
        letter(db_session, "Annas Geheimnis", is_private=True)
        letter(db_session, "Zoes Brief", owner="zoe", tribe_id="other")
        with signed_in(client, "ben"):
            assert found(client) == ["Annas Brief"]
            assert found(client, search="geheimnis") == []
            assert found(client, search="zoe") == []
        with signed_in(client, "zoe"):
            html = client.get("/files", params={"person": "anna"}).text
            assert titles(html) == ["Zoes Brief"]  # a stranger's id is no filter
            assert "Anna" not in html

    def test_person_holds_own_letters_and_copies(self, client, db_session, tribe):
        letter(db_session, "Annas Brief")
        copied = letter(db_session, "Für beide")
        letter(db_session, "Bens Brief", owner="ben")
        letter(db_session, "Ohne Person", assignment_pending=True)
        db_session.add(DocumentRecipient(file_id=copied, user_id="ben", tribe_id="sonntag", reason="tribe"))
        db_session.commit()
        with signed_in(client, "anna"):
            assert found(client, person="ben") == ["Bens Brief", "Für beide"]
            assert found(client, person="anna") == ["Für beide", "Annas Brief"]
            assert "Ohne Person" in found(client)

    def test_shared_letters_new_ones_and_open_questions(self, client, db_session, tribe):
        old = datetime.now(timezone.utc) - timedelta(days=30)
        both = letter(db_session, "Für beide", created_at=old)
        letter(db_session, "Bens Brief", owner="ben")
        db_session.add(DocumentRecipient(file_id=both, user_id="ben", tribe_id="sonntag", reason="tribe"))
        gap = letter(db_session, "Lücke", page_completeness="incomplete", page_completeness_detail="{}")
        question = AttentionItem(
            kind="review", owner_id="anna", file_id=both, answerable_by='"owner"', options="[]", question="?"
        )
        db_session.add(question)
        db_session.commit()
        with signed_in(client, "anna"):
            assert found(client, show="shared") == ["Für beide"]
            assert found(client, show="shared", person="ben") == ["Für beide"]
            assert found(client, show="new") == []  # they have no date of their own
            assert found(client, show="added") == ["Lücke", "Bens Brief"]
            assert found(client, show="nonsense") == ["Lücke", "Bens Brief", "Für beide"]
            html = client.get("/files", params={"show": "open"}).text
            assert titles(html) == ["Lücke", "Für beide"] and gap
            assert f'href="/attention/cards?first={question.id}"' in html
            assert 'href="/attention/ask?kind=page"' in html
            assert 'title="Anna Sonntag, Ben Sonntag"' in html

    def test_scans_that_became_letters_and_doubles_are_left_out(self, client, db_session, tribe):
        stack = letter(db_session, "Stapel")
        db_session.add(DocumentSplitProposal(file_id=stack, status="applied", detector_version=1))
        db_session.commit()
        letter(db_session, "Doppelt", is_duplicate=True)
        letter(db_session, "Alt", superseded_by_id=letter(db_session, "Neu"))
        with signed_in(client, "anna"):
            assert found(client) == ["Neu"]

    def test_pages_and_periods(self, client, db_session, tribe):
        now = datetime.now(timezone.utc)
        for number in range(32):
            letter(db_session, f"Brief {number:02d}", created_at=now - timedelta(days=400 * (number > 30)))
        with signed_in(client, "anna"):
            first = client.get("/files").text
            assert len(titles(first)) == 30
            assert "1 to 30 of 32" in first and 'href="/files?page=2" rel="next"' in first
            assert "<h2>Today</h2>" in first
            second = client.get("/files", params={"page": 2}).text
            assert titles(second)[-1] == "Brief 31"
            assert f"<h2>{(now - timedelta(days=400)).year}</h2>" in second
            assert len(found(client, page=99)) == 2

    def test_classic_for_filters_and_when_switched_off(self, client, db_session, tribe):
        letter(db_session, "Brief")
        with signed_in(client, "anna"):
            for query in ("status=failed", "tags=x", "ui=classic", "sort_by=id"):
                assert 'id="results"' not in client.get(f"/files?{query}").text
        with signed_in(client, "anna", interface="classic"):
            assert 'id="results"' not in client.get("/files").text

    def test_classic_appears_when_the_new_page_fails(self, client, db_session, tribe):
        letter(db_session, "Brief")
        with signed_in(client, "anna"), patch("app.views.next_find.find_letters", side_effect=RuntimeError):
            answer = client.get("/files")
        assert answer.status_code == 200 and 'id="results"' not in answer.text

    def test_titles_are_text(self, client, db_session, tribe):
        letter(db_session, "<img src=x>", sender="<b>Bank</b>")
        with signed_in(client, "anna"):
            html = client.get("/files", params={"search": '"><script>'}).text
            assert "<script>&" not in html and '"><script>' not in html
            assert "&lt;img src=x&gt;" in client.get("/files").text


def show(client, browser, **options):
    """Open the page; every search goes to the real app."""

    def answer(route):
        target = route.request.url.split("app.test", 1)[-1]
        if not target.startswith("/files"):
            return False
        route.fulfill(body=client.get(target).text, content_type="text/html; charset=utf-8")
        return True

    options = {"viewport": {"width": 1280, "height": 800}, "reduced_motion": "reduce", **options}
    page = open_page(browser, client.get("/files").text, answer, "/files", **options)
    page.set_default_timeout(5000)
    return page


@pytest.mark.integration
class TestInTheBrowser:
    def test_search_while_typing_person_and_reset(self, client, db_session, tribe, browser):
        letter(db_session, "Abschlag Strom", sender="Stadtwerke")
        letter(db_session, "Zeugnis", owner="ben")
        with signed_in(client, "anna"):
            page = show(client, browser)
            rows = page.locator("#results .entry strong")
            page.get_by_role("searchbox").type("stadt", delay=20)
            page.wait_for_url("**/files?search=stadt")
            assert rows.all_inner_texts() == ["Abschlag Strom"]
            page.get_by_role("radio", name="Ben Sonntag").check()
            page.get_by_text("No letter found.").wait_for()
            page.get_by_role("link", name="Clear the search").click()
            page.wait_for_url("https://app.test/files")
            page.get_by_text("2 letters").wait_for()
            assert rows.count() == 2
            assert page.get_by_role("radio", name="All", exact=True).is_checked()
            assert not page.problems

    def test_limits_keep_their_numbers_right(self, client, db_session, tribe, browser):
        both = letter(db_session, "Für beide")
        letter(db_session, "Bens Brief", owner="ben")
        db_session.add(DocumentRecipient(file_id=both, user_id="ben", tribe_id="sonntag", reason="tribe"))
        db_session.commit()
        with signed_in(client, "anna"):
            page = show(client, browser)
            rows = page.locator("#results .entry strong")
            page.get_by_role("radio", name="Newly imported 2").check()
            page.get_by_role("radio", name="Anna Sonntag").check()
            page.get_by_role("radio", name="Newly imported 1").wait_for()
            assert rows.all_inner_texts() == ["Für beide"]
            page.get_by_role("radio", name="Shared 1").check()
            page.wait_for_url("**/files?person=anna&show=shared")
            assert page.locator(".holders .avatar").count() == 2
            assert not page.problems

    @pytest.mark.parametrize("width", [320, 390, 768, 1280])
    def test_fits_and_can_be_touched(self, client, db_session, tribe, browser, width):
        letter(db_session, "Rindfleischetikettierungsüberwachungsaufgabenübertragungsgesetz", sender="Ein Amt " * 9)
        letter(db_session, "Ohne Person", assignment_pending=True)
        for number in range(30):
            letter(db_session, f"Brief {number}", owner="ben")
        with signed_in(client, "anna", "de"):
            page = show(client, browser, viewport={"width": width, "height": 800})
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            small = page.evaluate(
                """[...document.querySelectorAll('main a, main input, main label')].filter(e => e.offsetParent)
                .map(e => [e.textContent.trim().slice(0, 30), e.getBoundingClientRect()])
                .filter(([, r]) => r.width < 44 || r.height < 44).map(([name]) => name)"""
            )
            assert not small
            assert not page.problems
