"""Questions about the whole archive (#478): what is searched, for whom, and the page in both interfaces."""

import json
import runpy
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.models import DocumentFact, FileRecord, KnowledgeResearchJob, UserProfile
from app.services.archive_questions import ANALYSIS, DEADLINES, LIST, LOOKUP, QuestionPlan, read_plan
from app.services.mcp_tools import Hit
from app.utils.ai_consent import ai_owner_scope
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in

FALLBACK = QuestionPlan(LOOKUP, ("words",))


@pytest.fixture
def multi_user(client, monkeypatch):
    """Switch accounts on after ``client`` has started the app."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "enable_search", True)
    monkeypatch.setattr(settings, "vector_index_enabled", False)


@pytest.fixture
def tribes(db_session, multi_user):
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def letter(db, title: str, owner: str = "anna", tribe_id: str = "sonntag", **fields) -> int:
    """Create a letter; ``day``, ``sender`` and ``amount`` go into its metadata."""
    metadata = {
        "title": title,
        "filename": f"{fields.pop('day', '2026-06-01')}_{title}",
        "absender": fields.pop("sender", ""),
        "monetary_amounts": [fields.pop("amount")] if "amount" in fields else [],
    }
    fields.setdefault("ocr_text", f"Text of {title}")
    return make_letter(db, owner, title, tribe_id, ai_metadata=json.dumps(metadata), **fields)


class Archive:
    """The AI and the full-text index as the tests want them; remembers what the AI was sent."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.plan: dict | str = {"kind": "lookup", "queries": ["text"]}
        self.answer = "Here it is [1], [2], [3]."
        self.finds: list[int] | None = None  # None: every document that may be searched
        self.prompts: list[list[dict[str, str]]] = []

    def chat_completion(self, messages, **_kwargs) -> str:
        self.prompts.append(messages)
        if "Plan how to search" in messages[0]["content"]:
            return self.plan if isinstance(self.plan, str) else json.dumps(self.plan)
        return self.answer

    def text_hits(self, _caller, queries, ids, _match, _withheld):
        found = ids if self.finds is None else [file_id for file_id in self.finds if file_id in ids]
        return {file_id: Hit(1.0, queries[0], "all", list(queries)) for file_id in found}, {}

    def ask(self, user: str = "anna", message: str = "What does it say?", **body):
        with (
            signed_in(self.client, user),
            patch("app.utils.ai_provider.get_ai_provider", return_value=self),
            patch("app.services.archive_questions._text_hits", self.text_hits),
        ):
            return self.client.post("/api/knowledge/chat", json={"message": message, **body})

    def used(self, user: str = "anna") -> list[int]:
        """Return the documents the answer for *user* was made from."""
        response = self.ask(user)
        assert response.status_code == 200, response.text
        return [source["document_id"] for source in response.json()["sources"]]


@pytest.fixture
def archive(client, tribes) -> Archive:
    return Archive(client)


@pytest.mark.unit
class TestPlan:
    def test_everything_named_in_the_question(self):
        answer = """Sure: {"kind": "list", "queries": ["Rechnung", " Rechnung ", "invoice", 5], "sender": " Stadt  Köln ",
        "date_from": "2026-03-01", "date_to": "2026-03-31", "min_amount": 500, "max_amount": null}"""
        assert read_plan(answer, FALLBACK) == QuestionPlan(
            LIST, ("Rechnung", "invoice"), "Stadt Köln", date(2026, 3, 1), date(2026, 3, 31), 500.0, None
        )

    @pytest.mark.parametrize("answer", ["", "no idea", "{broken", "[1, 2]", "{]}"])
    def test_without_json_the_words_are_searched(self, answer):
        assert read_plan(answer, FALLBACK) == FALLBACK

    @pytest.mark.parametrize("named", [{"subject": "car insurance"}, {"sender": "HUK"}])
    def test_deadline_of_one_contract_is_searched_in_the_documents(self, named):
        """The list of all deadlines hid the contract that was meant."""
        answer = {"kind": DEADLINES, "queries": ["Kfz"], "date_from": "2027-01-01", **named}
        assert read_plan(json.dumps(answer), FALLBACK) == QuestionPlan(LOOKUP, ("Kfz",))
        for general in (None, " "):
            assert read_plan(json.dumps({"kind": DEADLINES, "subject": general}), FALLBACK).kind == DEADLINES

    def test_what_makes_no_sense_is_left_out(self):
        answer = {"kind": "delete", "queries": "x", "sender": 3, "date_from": "soon", "min_amount": True}
        assert read_plan(json.dumps(answer), FALLBACK) == FALLBACK
        turned = {"date_from": "2026-05-01", "date_to": "2026-04-01", "min_amount": 9, "max_amount": 1}
        assert not read_plan(json.dumps(turned), FALLBACK).filtered


@pytest.mark.integration
class TestAnswers:
    def test_invoices_of_a_month_over_an_amount(self, archive, db_session):
        """The example of the issue: "Show me invoices from last March over $500"."""
        fits = letter(db_session, "Dachdecker", day="2026-03-12", amount="812,50 EUR", sender="Dach Meier")
        later = letter(db_session, "Heizung", day="2026-03-20", amount="1.200,00 EUR", sender="Heiz AG")
        letter(db_session, "Zu klein", day="2026-03-14", amount="20,00 EUR")
        letter(db_session, "Zu alt", day="2025-03-14", amount="900,00 EUR")
        archive.plan = {
            "kind": "list",
            "queries": [],
            "date_from": "2026-03-01",
            "date_to": "2026-03-31",
            "min_amount": 500,
        }
        archive.finds = []
        data = archive.ask().json()
        assert [source["document_id"] for source in data["sources"]] == [later, fits]
        assert data["sources"][1]["date"] == "2026-03-12"
        assert data["sources"][1]["sender"] == "Dach Meier"
        assert data["coverage"]["matching_documents"] == 2
        assert data["coverage"]["truncated"] is False
        assert "812" in archive.prompts[-1][-1]["content"]

    def test_filters_that_nothing_fits_are_dropped_and_the_ai_is_told(self, archive, db_session):
        only = letter(db_session, "Vertrag", day="2024-01-01")
        archive.plan = {"kind": "list", "queries": ["Vertrag"], "date_from": "2026-01-01"}
        data = archive.ask().json()
        assert [source["document_id"] for source in data["sources"]] == [only]
        assert data["coverage"]["strategy"] == "nothing_fits_period_sender_or_amount"
        assert "nothing_fits_period_sender_or_amount" in json.dumps(archive.prompts[-1])

    def test_nothing_found_costs_no_second_ai_call(self, archive, db_session):
        letter(db_session, "Vertrag")
        archive.finds = []
        assert archive.ask().json()["retrieved_count"] == 0
        assert len(archive.prompts) == 1

    def test_follow_up_knows_the_question_before(self, archive, db_session):
        letter(db_session, "Vertrag")
        history = [{"role": "user", "content": "How much was the rent?"}, {"role": "assistant", "content": "900 [1]."}]
        assert archive.ask(message="And in 2025?", history=history).status_code == 200
        assert "How much was the rent?" in archive.prompts[0][-1]["content"]

    def test_meaning_and_words_are_searched_together(self, archive, db_session, monkeypatch):
        words = letter(db_session, "Words")
        meaning = letter(db_session, "Meaning")
        monkeypatch.setattr(settings, "vector_index_enabled", True)
        archive.finds = [words]
        hits = [{"score": 0.9, "payload": {"document_id": meaning, "text": "a passage"}}]
        with patch("app.utils.vector_index.QdrantVectorIndex.search", return_value=hits):
            assert sorted(archive.used()) == [words, meaning]

    def test_newer_document_first_when_both_fit_equally(self, archive, db_session, monkeypatch):
        """The current contract must not be hidden by an old one."""
        new = letter(db_session, "New insurer", day="2026-11-23")
        old = letter(db_session, "Old insurer", day="2009-05-16")
        monkeypatch.setattr(settings, "vector_index_enabled", True)
        archive.finds = [old, new]
        hits = [{"score": 0.9, "payload": {"document_id": file_id, "text": "a passage"}} for file_id in (new, old)]
        with patch("app.utils.vector_index.QdrantVectorIndex.search", return_value=hits):
            archive.ask()
        prompt = archive.prompts[-1][-1]["content"]
        assert prompt.index("New insurer") < prompt.index("Old insurer")

    def test_german_answers_say_du(self, archive, db_session):
        letter(db_session, "Vertrag")
        archive.ask()
        assert "address the user with 'du'" in archive.prompts[-1][0]["content"]


def fact(db, file_id: int, due: date | None, label: str, owner: str = "anna", **fields) -> None:
    db.add(DocumentFact(file_id=file_id, owner_id=owner, kind="deadline", due_date=due, label=label, **fields))
    db.commit()


@pytest.mark.integration
class TestDeadlines:
    @pytest.fixture(autouse=True)
    def january(self, archive):
        archive.plan = {
            "kind": DEADLINES,
            "queries": ["Frist"],
            "date_from": "2027-01-01",
            "date_to": "2027-01-31",
        }

    def test_known_deadlines_of_the_period_soonest_first(self, archive, db_session):
        late = letter(db_session, "Late")
        soon = letter(db_session, "Soon", day="2026-12-01")
        other = letter(db_session, "Other")
        fact(db_session, late, date(2027, 1, 31), "Object", amount_cents=1250, currency="EUR", payee="Stadt")
        fact(db_session, soon, date(2027, 1, 1), "Pay")
        fact(db_session, other, date(2027, 2, 1), "Too late")
        fact(db_session, other, date(2027, 1, 5), "Ticked off", status="done")
        fact(db_session, other, None, "Without a day")
        data = archive.ask().json()
        assert [source["document_id"] for source in data["sources"]] == [soon, late]
        assert data["coverage"]["strategy"] == "known_deadlines"
        prompt = archive.prompts[-1][-1]["content"]
        assert "2027-01-31, Object, Stadt, 12.50 EUR" in prompt
        assert "Too late" not in prompt
        assert "Ticked off" not in prompt

    def test_without_a_period_everything_from_today_on(self, archive, db_session):
        file_id = letter(db_session, "Letter")
        fact(db_session, file_id, date.today() - timedelta(days=1), "Yesterday")
        fact(db_session, file_id, date.today(), "Today")
        archive.plan = {"kind": DEADLINES, "queries": ["Frist"]}
        archive.ask()
        prompt = archive.prompts[-1][-1]["content"]
        assert "Today" in prompt
        assert "Yesterday" not in prompt

    def test_only_own_documents_that_may_go_to_the_ai(self, archive, db_session):
        mine = letter(db_session, "Mine")
        secret = letter(db_session, "Secret", protection_level="E")
        bens = letter(db_session, "Of Ben", owner="ben", is_private=True)
        foreign = letter(db_session, "Foreign", owner="zoe", tribe_id="other")
        for file_id, owner in ((mine, "anna"), (secret, "anna"), (bens, "ben"), (foreign, "zoe")):
            fact(db_session, file_id, date(2027, 1, 10), f"Fact of {file_id}", owner=owner)
        assert archive.used("anna") == [mine]
        sent = json.dumps(archive.prompts)
        assert not [file_id for file_id in (secret, bens, foreign) if f"Fact of {file_id}" in sent]
        assert archive.used("zoe") == [foreign]

    def test_found_contract_comes_with_its_deadline(self, archive, db_session):
        contract = letter(db_session, "Kfz")
        other = letter(db_session, "Hausrat")
        fact(db_session, contract, date(2027, 11, 30), "Last day to cancel")
        fact(db_session, contract, date(2027, 1, 1), "Already done", status="done")
        fact(db_session, other, date(2027, 1, 3), "Something else")
        archive.plan = {"kind": DEADLINES, "queries": ["Kfz"], "subject": "car insurance"}
        archive.finds = [contract]
        archive.ask()
        prompt = archive.prompts[-1][-1]["content"]
        assert "2027-11-30, Last day to cancel" in prompt
        assert "Already done" not in prompt
        assert "Something else" not in prompt

    def test_nothing_known_searches_the_texts_and_says_so(self, archive, db_session):
        only = letter(db_session, "Letter", day="2025-03-03")
        data = archive.ask().json()
        assert [source["document_id"] for source in data["sources"]] == [only]
        assert data["coverage"]["strategy"] == "no_known_deadline_in_period"


@pytest.mark.integration
class TestWhatMayBeUsed:
    def test_only_documents_the_person_may_open(self, archive, db_session):
        """A member of the same Tribe sees shared post, not private letters; another Tribe sees nothing of it."""
        shared = letter(db_session, "Shared")
        private = letter(db_session, "Private", is_private=True)
        foreign = letter(db_session, "Foreign", owner="zoe", tribe_id="other")
        assert sorted(archive.used("anna")) == [shared, private]
        assert archive.used("ben") == [shared]
        assert archive.used("zoe") == [foreign]

    def test_level_e_and_replaced_documents_never_reach_the_ai(self, archive, db_session):
        bank = letter(db_session, "Bank", protection_level="D2")
        letter(db_session, "Passwords", protection_level="E", ocr_text="secret code 4711")
        letter(db_session, "Old scan", superseded_at=datetime.now(timezone.utc))
        assert archive.used() == [bank]
        assert "4711" not in json.dumps(archive.prompts)
        assert "Passwords" not in json.dumps(archive.prompts)

    def test_documents_of_somebody_who_objected_to_ai_are_left_out(self, archive, db_session):
        mine = letter(db_session, "Mine")
        letter(db_session, "Of Ben", owner="ben")
        db_session.query(UserProfile).filter_by(user_id="ben").update({"ai_processing_enabled": False})
        db_session.commit()
        assert archive.used("anna") == [mine]
        assert archive.ask("ben").status_code == 403

    def test_long_questions_leave_level_e_out_too(self, archive, db_session):
        """When the job is queued, and again when it runs: the level may have been raised in between."""
        from app.tasks import knowledge_research as research

        kept, raised = letter(db_session, "Strom"), letter(db_session, "Strom alt")
        letter(db_session, "Passwords", protection_level="E")
        letter(db_session, "Old scan", superseded_at=datetime.now(timezone.utc))
        archive.plan = {"kind": ANALYSIS, "queries": ["Strom"]}
        with patch("app.tasks.knowledge_research.run_knowledge_research.delay"):
            assert archive.ask(message="How much for power?").status_code == 202
        job = db_session.query(KnowledgeResearchJob).one()
        assert sorted(json.loads(job.accessible_file_ids_json)) == [kept, raised]

        db_session.query(FileRecord).filter_by(id=raised).update({"protection_level": "E"})
        db_session.commit()
        seen = []

        def stop(ids, *_args, **_kwargs):
            seen.append(sorted(ids))
            raise RuntimeError("far enough")

        with (
            ai_owner_scope(None),  # the task names its account; the worker's guard resets that, here this does
            patch.object(research, "SessionLocal", return_value=nullcontext(db_session)),
            patch.object(research, "_plan_research"),
            patch.object(research, "_candidate_ids", stop),
        ):
            research.run_knowledge_research.run(job.id)
        assert seen == [[kept]]

    def test_only_a_few_long_questions_at_once(self, archive, db_session):
        letter(db_session, "Strom")
        archive.plan = {"kind": ANALYSIS, "queries": ["Strom"]}
        now = datetime.now(timezone.utc)

        def job(number: int, owner: str, age: timedelta) -> KnowledgeResearchJob:
            return KnowledgeResearchJob(
                id=f"job-{number}", owner_id=owner, accessible_file_ids_json="[]", cache_key=f"{number:064d}", question="?", state="running",
                created_at=now - age,
            )  # fmt: skip

        db_session.add_all([job(1, "anna", timedelta()), job(2, "anna", timedelta()), job(3, "zoe", timedelta())])
        db_session.add(job(4, "anna", timedelta(hours=2)))  # lost with its worker
        db_session.commit()
        with patch("app.tasks.knowledge_research.run_knowledge_research.delay"):
            assert archive.ask(message="How much for power?").status_code == 202
            assert archive.ask(message="How much for water?").status_code == 429


@pytest.mark.integration
class TestPage:
    @pytest.mark.parametrize("interface", ["classic", "next"])
    def test_question_is_filled_in_but_not_as_markup(self, client, tribes, interface):
        with signed_in(client, "anna", interface=interface):
            html = client.get("/ask", params={"q": "</textarea><script>x</script>"}).text
        assert "&lt;/textarea&gt;&lt;script&gt;" in html
        assert "ask-archive.js" in html
        assert ("/static/next/app.css" in html) == (interface == "next")

    @pytest.mark.parametrize("interface", ["classic", "next"])
    def test_without_ai_the_page_says_so(self, client, db_session, tribes, interface):
        db_session.query(UserProfile).filter_by(user_id="anna").update({"ai_processing_enabled": False})
        db_session.commit()
        with signed_in(client, "anna", interface=interface):
            html = client.get("/ask").text
        assert "/account/privacy" in html
        assert "ask-archive.js" not in html

    def test_sign_in_is_needed(self, monkeypatch):
        """Loaded as in an installation with accounts, where ``require_login`` is not a no-op."""
        from app.views import ask_archive

        monkeypatch.setattr("app.auth.AUTH_ENABLED", True)
        page = runpy.run_path(ask_archive.__file__)
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="for this test only")
        app.include_router(page["router"])
        answer = TestClient(app).get("/ask", follow_redirects=False)
        assert answer.status_code in (302, 303)
        assert "/login" in answer.headers["location"]

    def test_page_is_gone_without_any_index(self, client, tribes, monkeypatch):
        monkeypatch.setattr(settings, "enable_search", False)
        with signed_in(client, "anna"):
            assert client.get("/ask").status_code == 404
            assert "/ask" not in client.get("/files").text

    def test_ways_to_the_page(self, client, tribes):
        with signed_in(client, "anna"):
            assert 'href="/ask?q=rent"' in client.get("/files?search=rent").text
        with signed_in(client, "anna", interface="classic"):
            assert 'href="/ask"' in client.get("/").text


@pytest.mark.integration
def test_search_page_hands_over_what_was_typed(browser, client, tribes):
    with signed_in(client, "anna", interface="classic"):
        html = client.get("/search").text
    page = open_page(browser, html, path="/search")
    page.fill("#search-input", "rent & power")
    with page.expect_request("**/ask?*") as asked:
        page.click("#ask-archive-link")
    assert asked.value.url.endswith("/ask?q=rent%20%26%20power")
    assert page.problems == []


ANSWER = {
    "answer": "It was 84 EUR [1], see [1, 2] and [9].\n<img src=x onerror=alert(1)>",
    "retrieved_count": 2,
    "sources": [
        {"number": 1, "document_id": 7, "title": "<b>Power</b>", "date": "2026-03-12", "sender": "Stadtwerke"},
        {"number": 2, "document_id": 8, "title": None, "filename": None, "date": None, "sender": None},
    ],
    "coverage": {"truncated": True},
}


@pytest.mark.integration
@pytest.mark.parametrize("interface", ["classic", "next"])
class TestInBrowser:
    @staticmethod
    def open(browser, client, interface: str, answers: list, width: int = 390):
        """Open the page; each question takes the next of *answers* (status, body)."""
        sent = []

        def serve(route):
            url = route.request.url
            if "/api/knowledge/" not in url:
                return False
            sent.append((url.split("app.test")[1], route.request.post_data_json if route.request.post_data else None))
            status, body = answers.pop(0) if not url.endswith("/cancel") else (200, {})
            route.fulfill(status=status, body=json.dumps(body), content_type="application/json")
            return True

        with signed_in(client, "anna", interface=interface):
            html = client.get("/ask?q=How+much%3F").text
        page = open_page(browser, html, serve, "/ask", viewport={"width": width, "height": 800})
        page.sent = sent
        return page

    def test_answer_with_links_and_follow_up(self, browser, client, tribes, interface):
        page = self.open(browser, client, interface, [(200, ANSWER), (200, ANSWER)])
        assert page.sent == []  # a link never asks by itself
        page.keyboard.press("Enter")
        page.wait_for_selector("[data-list] a")
        answer = page.locator("[data-log] [data-answer]")
        assert "<img src=x" in answer.inner_text()
        assert page.locator("[data-log] img").count() == 0
        links = answer.locator("a").evaluate_all("all => all.map((a) => [a.textContent, a.getAttribute('href')])")
        assert links == [["[1]", "/files/7"], ["[1]", "/files/7"], ["[2]", "/files/8"]]
        assert "[9]" in answer.inner_text()
        sources = page.locator("[data-list]").inner_text()
        assert "<b>Power</b>" in sources and "Stadtwerke" in sources and "Document 8" in sources
        assert page.locator("[data-log] [data-note]").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= 390

        page.fill("textarea", "And before?")
        page.click("[data-send]")
        page.wait_for_function("document.querySelectorAll('[data-log] [data-list] a').length === 4")
        assert [turn["role"] for turn in page.sent[1][1]["history"]] == ["user", "assistant"]
        page.click("[data-new]")
        assert page.locator("[data-log] article").count() == 0
        assert page.locator("[data-examples]").is_visible()
        assert page.problems == []

    def test_long_question_shows_how_far_it_is(self, browser, client, tribes, interface):
        job = {"job_id": "abc", "state": "running", "processed_documents": 3, "total_documents": 9}
        page = self.open(
            browser, client, interface, [(202, job), (200, job | {"state": "completed", "result": ANSWER})]
        )
        page.click("[data-send]")
        page.wait_for_function("document.querySelector('[data-log] [data-answer]').textContent.includes('3 of 9')")
        page.wait_for_selector("[data-list] a")
        assert page.sent[1][0] == "/api/knowledge/research/abc"

    def test_long_question_can_be_stopped(self, browser, client, tribes, interface):
        job = {"job_id": "abc", "state": "running", "processed_documents": 3, "total_documents": 9}
        page = self.open(browser, client, interface, [(202, job)] + [(200, job)] * 9)
        page.click("[data-send]")
        page.wait_for_function("document.querySelector('[data-log] [data-answer]').textContent.includes('3 of 9')")
        with page.expect_request("**/research/abc/cancel"):
            page.click("[data-log] [data-stop]")
        page.wait_for_selector("[data-send]:enabled")
        assert page.locator("textarea").input_value() == "How much?"

    @pytest.mark.parametrize(("status", "words"), [(429, "Too many"), (403, "switched off"), (502, "did not work")])
    def test_errors_in_plain_words(self, browser, client, tribes, interface, status, words):
        page = self.open(browser, client, interface, [(status, {"detail": "Internal <detail>"})])
        page.click("[data-send]")
        page.wait_for_selector("[data-send]:enabled")
        text = page.locator("[data-log]").inner_text()
        assert words in text and "Internal" not in text
        assert page.locator("textarea").input_value() == "How much?"

    def test_everything_can_be_tapped(self, browser, client, tribes, interface):
        page = self.open(browser, client, interface, [(200, ANSWER)], width=320)
        page.click("[data-send]")
        page.wait_for_selector("[data-list] a")
        small = page.evaluate(
            """(least) => [...document.querySelectorAll('#ask-archive button, [data-list] a')]
                .filter((item) => item.offsetParent && item.getBoundingClientRect().height < least)
                .map((item) => item.textContent.trim())""",
            44 if interface == "next" else 36,  # the buttons of the classic design are smaller
        )
        assert small == []
        assert page.evaluate("document.documentElement.scrollWidth") <= 320
