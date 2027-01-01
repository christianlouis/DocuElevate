"""Page of one letter in the new interface (#1757): what it shows to whom, and correcting it with the real API."""

import io
import json
import re
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from PIL import Image

from app.config import settings
from app.models import DocumentFact, FileProcessingStep, FileRecord, FileShare, MetadataCorrection, UserProfile
from app.utils.document_summary import build_document_summary
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in


@pytest.fixture
def multi_user(client, monkeypatch):
    """Switch accounts on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture
def tribe(db_session, multi_user):
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer", "yan": "Yan Sommer"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


METADATA = {
    "title": "Abschlag Strom",
    "absender": "Stadtwerke Köln",
    "filename": "2026-01-07_Abschlag.pdf",
    "monetary_amounts": ["84,20 EUR"],
    "language": "de",
}


def letter(db, owner: str = "anna", tribe_id: str = "sonntag", metadata: dict | None = None, **fields) -> int:
    data = METADATA if metadata is None else metadata
    return make_letter(db, owner, "Abschlag Strom", tribe_id, ai_metadata=json.dumps(data), **fields)


def payment(db, file_id: int, owner: str = "anna", cents: int | None = 8420) -> int:
    fact = DocumentFact(
        file_id=file_id,
        owner_id=owner,
        kind="payment_due",
        label="Strom",
        amount_cents=cents,
        currency="EUR",
        due_date=date(2026, 1, 15),
    )
    db.add(fact)
    db.commit()
    return int(fact.id)


def task(db, file_id: int, label: str = "Neue Risiken melden", owner: str = "anna", **values) -> int:
    values = {"kind": "deadline", "due_date": date.today() + timedelta(days=20), **values}
    fact = DocumentFact(file_id=file_id, owner_id=owner, label=label, **values)
    db.add(fact)
    db.commit()
    return int(fact.id)


def fields(html: str) -> dict[str, str]:
    """Return what the page shows, by the name next to it."""
    lines = re.findall(r'class="field".*?<span>(.*?)</span><b[^>]*>(.*?)</b>', html, re.S)
    return {
        name: re.sub(r"\s+", " ", re.sub(r'<span class="avatar".*?</span>|<.*?>', "", value)).strip()
        for name, value in lines
    }


def get(db, model, row_id: int):
    db.expire_all()
    return db.get(model, row_id)


@pytest.mark.integration
class TestWhoSeesWhat:
    def test_owner(self, client, db_session, tribe):
        file_id = letter(db_session)
        payment(db_session, file_id)
        with signed_in(client, "anna"):
            html = client.get(f"/files/{file_id}").text
        assert fields(html) == {
            "From": "Stadtwerke Köln",
            "For": "Anna Sonntag",
            "Amount": "84.20 €",
            "Pay by": "01/15/2026",
            "Letter date": "01/07/2026",
            "Filed in": "Only in DocuElevate",
            "On paper": "Give it a number",
            "Matter": "Link with another letter",
            "About": "Say whom",
            "Copy for": "Pass on",
        }
        assert html.count("data-field=") == 8  # everything and the title can be corrected

    def test_member_reads_and_editor_corrects(self, client, db_session, tribe):
        file_id = letter(db_session)
        with signed_in(client, "ben"):
            html = client.get(f"/files/{file_id}").text
            assert fields(html)["From"] == "Stadtwerke Köln"
            assert "data-field" not in html and "Filed in" not in html
            db_session.add(FileShare(file_id=file_id, owner_id="anna", shared_with_user_id="ben", role="editor"))
            db_session.commit()
            html = client.get(f"/files/{file_id}").text
            assert 'data-field="sender"' in html and 'data-field="person"' not in html

    @pytest.mark.parametrize("private", [True, False])
    def test_others_get_the_classic_not_found_page(self, client, db_session, tribe, private):
        file_id = letter(db_session, is_private=private)
        with signed_in(client, "ben" if private else "zoe"):
            answer = client.get(f"/files/{file_id}")
        assert answer.status_code == 404
        assert "Abschlag" not in answer.text and "letter-facts" not in answer.text

    def test_places_only_for_those_who_may_change_them(self, client, db_session, tribe):
        file_id = letter(db_session)
        for name, status in (("dropbox", "success"), ("webdav", "failure")):
            db_session.add(FileProcessingStep(file_id=file_id, step_name=f"upload_to_{name}", status=status))
        db_session.commit()
        with signed_in(client, "anna"):
            html = client.get(f"/files/{file_id}").text
            assert fields(html)["Filed in"] == "Dropbox"
            place = html.split('data-field="place"')[1].split("</button>")[0]
            assert place.count('class="service"') == 1 and "#0061ff" in place  # the logo of Dropbox
            assert place.count("Zm-14 0 3 3 5-6") == 1  # one tick, none for the failed copy
            assert "Could not be filed in: WebDAV." in html
        with signed_in(client, "ben"):
            assert "Dropbox" not in client.get(f"/files/{file_id}").text

    def test_a_letter_without_a_person_leads_to_the_question(self, client, db_session, tribe):
        file_id = letter(db_session, assignment_pending=True, tribe_intake=True, is_private=True)
        with signed_in(client, "anna"):
            html = client.get(f"/files/{file_id}").text
        assert fields(html)["For"] == "Nobody yet"
        assert 'data-field="person"' not in html

    def test_legal_hold_keeps_the_owner(self, client, db_session, tribe):
        file_id = letter(db_session, legal_hold=True)
        with signed_in(client, "anna"):
            assert 'data-field="person"' not in client.get(f"/files/{file_id}").text

    def test_classic_when_off_chosen_or_failing(self, client, db_session, tribe):
        file_id = letter(db_session)
        with signed_in(client, "anna", interface="classic"):
            assert "letter-facts" not in client.get(f"/files/{file_id}").text
        with signed_in(client, "anna"):
            assert "letter-facts" not in client.get(f"/files/{file_id}?ui=classic").text
            with patch("app.views.next_letter._context", side_effect=RuntimeError):
                answer = client.get(f"/files/{file_id}")
        assert answer.status_code == 200 and "letter-facts" not in answer.text

    def test_content_is_text(self, client, db_session, tribe):
        file_id = letter(db_session, metadata={"title": "x", "absender": '"><img src=x onerror=alert(1)>'})
        with signed_in(client, "anna"):
            assert "<img src=x" not in client.get(f"/files/{file_id}").text

    def test_letter_without_anything_read(self, client, db_session, tribe):
        file_id = make_letter(db_session, "anna", "scan", "sonntag")
        with signed_in(client, "anna"):
            html = client.get(f"/files/{file_id}").text
        assert "This letter is still being read." in html
        assert fields(html)["From"] == "Add"


@pytest.mark.integration
class TestWhatIsToDo:
    """The open entries of "what is coming up" stand at the letter they come from."""

    def test_deadline_and_payment_stand_at_the_letter(self, client, db_session, tribe):
        file_id = letter(db_session)
        paid = payment(db_session, file_id)
        db_session.get(DocumentFact, paid).iban = "stored"
        open_id = task(db_session, file_id)
        task(db_session, file_id, "Schon erledigt", status="done")
        with signed_in(client, "anna"):
            html = client.get(f"/files/{file_id}").text
        assert re.findall(r'data-task="(\d+)"', html) == [str(paid), str(open_id)]  # the soonest first
        assert "Neue Risiken melden" in html and "Schon erledigt" not in html
        assert html.count('class="late"') == 1  # the payment of January 2026
        assert f'href="/upcoming?pay={paid}"' in html and f"pay={open_id}" not in html

    def test_readers_see_it_but_cannot_answer(self, client, db_session, tribe):
        file_id = letter(db_session)
        db_session.get(DocumentFact, payment(db_session, file_id)).iban = "stored"
        fact_id = task(db_session, file_id)
        with signed_in(client, "ben"):
            html = client.get(f"/files/{file_id}").text
            assert f'data-task="{fact_id}"' in html
            assert "data-status" not in html and "/upcoming?pay" not in html
            assert client.patch(f"/api/facts/{fact_id}", json={"status": "done"}).status_code == 404
        with signed_in(client, "zoe"):
            assert "Neue Risiken melden" not in client.get(f"/files/{file_id}").text

    def test_nothing_without_open_entries_or_with_the_feature_off(self, client, db_session, tribe, monkeypatch):
        file_id = letter(db_session)
        with signed_in(client, "anna"):
            assert "letter-tasks" not in client.get(f"/files/{file_id}").text
            task(db_session, file_id)
            assert "letter-tasks" in client.get(f"/files/{file_id}").text
            monkeypatch.setattr(settings, "feature_tax_and_deadlines", False)
            assert "letter-tasks" not in client.get(f"/files/{file_id}").text

    def test_a_payment_that_a_reminder_replaced_is_left_out(self, client, db_session, tribe):
        file_id = letter(db_session)
        fact_id = payment(db_session, file_id)
        matter = {"current": {"id": 7, "title": "Strom"}, "hint": None, "can_place": False}
        with (
            signed_in(client, "anna"),
            patch("app.views.next_letter.matter_of_letter", return_value=matter),
            patch("app.views.next_letter.replaced_payments", return_value=frozenset({fact_id})) as replaced,
        ):
            assert "letter-tasks" not in client.get(f"/files/{file_id}").text
        assert replaced.call_args.kwargs == {"matter_ids": [7]}


@pytest.mark.integration
class TestCorrections:
    """What the API does with the new fields."""

    def change(self, client, file_id: int, **values):
        return client.patch(f"/api/files/{file_id}/metadata", json=values)

    def test_amount_reaches_the_payment_and_the_summary(self, client, db_session, tribe):
        file_id = letter(db_session)
        fact_id = payment(db_session, file_id)
        with signed_in(client, "anna"):
            assert self.change(client, file_id, betrag="1.090,5 €").status_code == 200
            assert fields(client.get(f"/files/{file_id}").text)["Amount"] == "1,090.50 €"
        fact = get(db_session, DocumentFact, fact_id)
        assert (fact.amount_cents, fact.currency, fact.source) == (109050, "EUR", "user")
        assert build_document_summary(db_session.get(FileRecord, file_id))["amount"] == "1.090,50 EUR"

    def test_two_payments_are_left_alone(self, client, db_session, tribe):
        file_id = letter(db_session)
        facts = [payment(db_session, file_id), payment(db_session, file_id, cents=500)]
        with signed_in(client, "anna"):
            self.change(client, file_id, betrag="1")
        assert [get(db_session, DocumentFact, one).amount_cents for one in facts] == [8420, 500]

    def test_empty_amount_goes_back_to_what_was_read(self, client, db_session, tribe):
        file_id = letter(db_session)
        with signed_in(client, "anna"):
            self.change(client, file_id, betrag="1")
            self.change(client, file_id, betrag="")
            assert fields(client.get(f"/files/{file_id}").text)["Amount"] == "84.20 €"

    @pytest.mark.parametrize("wrong", [{"betrag": "viel"}, {"date": "2026-02-30"}, {"bereich": "Gibt es nicht"}])
    def test_wrong_values_are_refused(self, client, db_session, tribe, wrong):
        file_id = letter(db_session)
        with signed_in(client, "anna"):
            assert self.change(client, file_id, **wrong).status_code == 422
        assert json.loads(get(db_session, FileRecord, file_id).ai_metadata) == METADATA

    def test_correction_taken_back_teaches_nothing(self, client, db_session, tribe, monkeypatch):
        monkeypatch.setattr(settings, "metadata_learn_from_corrections", True)
        file_id = letter(db_session)
        with signed_in(client, "anna"):
            self.change(client, file_id, absender="Falsch")
            assert db_session.query(MetadataCorrection).count() == 1
            self.change(client, file_id, absender="Stadtwerke Köln")
        assert db_session.query(MetadataCorrection).count() == 0

    def test_own_sender_wins_over_the_correspondent(self, client, db_session, tribe):
        file_id = letter(db_session, metadata={**METADATA, "correspondent": "SWK"})
        with signed_in(client, "anna"):
            assert fields(client.get(f"/files/{file_id}").text)["From"] == "SWK"
            self.change(client, file_id, absender="Stadtwerke")
            assert fields(client.get(f"/files/{file_id}").text)["From"] == "Stadtwerke"

    def test_strangers_and_readers_change_nothing(self, client, db_session, tribe):
        file_id = letter(db_session)
        for user in ("ben", "zoe"):
            with signed_in(client, user):
                assert self.change(client, file_id, betrag="1").status_code == 404
        assert json.loads(get(db_session, FileRecord, file_id).ai_metadata) == METADATA


def _paper(width: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, round(width * 1.414)), "white").save(out, "PNG")
    return out.getvalue()


def show(client, browser, file_id: int, calls: list | None = None, **options):
    """Open the page with the real app behind it. *calls* collects every change."""

    def answer(route):
        request = route.request
        target = request.url.split("app.test", 1)[-1]
        if "/pages/" in target:
            return False
        if calls is not None and request.method != "GET":
            calls.append((target, json.loads(request.post_data or "null")))
        body = {"content": request.post_data, "headers": {"Content-Type": "application/json"}}
        reply = client.request(request.method, target, **(body if request.post_data else {}))
        route.fulfill(status=reply.status_code, body=reply.content, content_type=reply.headers["content-type"])
        return True

    path = f"/files/{file_id}"
    options = {"viewport": {"width": 1280, "height": 800}, "reduced_motion": "reduce", **options}
    page = open_page(browser, client.get(path).text, answer, path, **options)
    # The first answer was made before; every later one must be fresh.
    page.route(f"https://app.test{path}", answer)
    page.set_default_timeout(5000)
    return page


def value(page, field: str) -> str:
    return page.locator(f'[data-field="{field}"] b').inner_text().strip()


@pytest.mark.integration
class TestInTheBrowser:
    @pytest.mark.parametrize(
        ("field", "typed", "shown", "before"),
        [
            ("sender", "Rheinenergie", "Rheinenergie", "Stadtwerke Köln"),
            ("amount", "90,5", "90.50 €", "84.20 €"),
            ("due", "2026-02-01", "02/01/2026", "01/15/2026"),
            ("date", "2025-12-31", "12/31/2025", "01/07/2026"),
        ],
    )
    def test_correct_and_take_back(self, client, db_session, tribe, browser, field, typed, shown, before):
        file_id = letter(db_session)
        fact_id = payment(db_session, file_id)
        with signed_in(client, "anna"):
            page = show(client, browser, file_id)
            assert value(page, field) == before
            page.locator(f'[data-field="{field}"]').click()
            page.locator("#edit-value").fill(typed)
            page.get_by_role("button", name="Save").click()
            page.get_by_text("Saved.").wait_for()
            assert value(page, field) == shown
            assert not page.locator("#edit").is_visible()
            page.get_by_role("button", name="Undo").click()
            page.get_by_text("Taken back").wait_for()
            assert value(page, field) == before
            assert not page.problems
        fact = get(db_session, DocumentFact, fact_id)
        assert (fact.amount_cents, fact.due_date) == (8420, date(2026, 1, 15))

    @pytest.mark.parametrize("status", ["done", "dismissed"])
    def test_answer_what_is_to_do_and_take_it_back(self, client, db_session, tribe, browser, status):
        file_id = letter(db_session)
        fact_id = task(db_session, file_id)
        with signed_in(client, "anna"):
            page = show(client, browser, file_id)
            line = page.locator(f'[data-task="{fact_id}"]')
            line.locator(f'[data-status="{status}"]').click()
            page.locator("#notice").get_by_text("Neue Risiken melden").wait_for()
            assert line.count() == 0
            assert get(db_session, DocumentFact, fact_id).status == status
            page.get_by_role("button", name="Undo").click()
            page.get_by_text("Taken back").wait_for()
            assert line.count() == 1
            assert not page.problems
        assert get(db_session, DocumentFact, fact_id).status == "open"

    @pytest.mark.parametrize("size", [(1280, 800), (390, 800)])
    def test_the_large_view_can_zoom(self, client, db_session, tribe, browser, size):
        file_id = letter(db_session)
        with signed_in(client, "anna"):
            page = show(client, browser, file_id, viewport={"width": size[0], "height": size[1]})
            page.route(
                "**/pages/*/thumbnail*", lambda route: route.fulfill(body=_paper(1000), content_type="image/png")
            )
            page.locator("#letter-paper").click()
            page.wait_for_function("document.querySelector('#viewer img').style.width")
            picture, stage = page.locator("#viewer img"), page.locator("#viewer .large")
            whole, room = picture.bounding_box(), stage.bounding_box()
            assert whole["height"] == pytest.approx(room["height"], abs=2) or whole["width"] == pytest.approx(
                room["width"], abs=2
            )
            page.locator('#viewer [data-zoom="in"]').click()
            assert picture.bounding_box()["width"] == pytest.approx(whole["width"] * 1.5, rel=0.01)
            assert page.evaluate(
                "viewer.scrollWidth <= viewer.clientWidth && viewer.scrollHeight <= viewer.clientHeight"
            )
            page.keyboard.press("0")
            assert picture.bounding_box()["width"] == pytest.approx(whole["width"], rel=0.01)
            assert not page.problems

    def test_title_and_a_wrong_amount(self, client, db_session, tribe, browser):
        file_id = letter(db_session)
        with signed_in(client, "anna"):
            page = show(client, browser, file_id)
            page.locator('[data-field="amount"]').click()
            page.locator("#edit-value").fill("viel")
            page.keyboard.press("Enter")
            page.get_by_text("That is not an amount").wait_for()
            page.keyboard.press("Escape")
            page.locator('[data-field="title"]').click()
            page.locator("#edit-value").fill("")
            page.keyboard.press("Enter")
            page.get_by_text("That does not fit here.").wait_for()
            page.locator("#edit-value").fill("Strom 2026")
            page.keyboard.press("Enter")
            page.get_by_role("heading", name="Strom 2026").wait_for()
            assert page.title().startswith("Strom 2026")

    def test_folder_and_filing_again(self, client, db_session, tribe, browser):
        db_session.query(UserProfile).filter_by(user_id="anna").update({"topic_folders": '["Haus", "Schule"]'})
        file_id = letter(db_session, metadata={**METADATA, "bereich": "Schule"})
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        db_session.add(
            FileProcessingStep(
                file_id=file_id,
                step_name="upload_to_dropbox",
                status="success",
                updated_at=yesterday,
                completed_at=yesterday,
            )
        )
        db_session.commit()
        calls: list = []
        with signed_in(client, "anna"), patch("app.api.files._retry_pipeline_step", return_value={}) as refile:
            page = show(client, browser, file_id, calls)
            assert value(page, "place") == "Schule\nDropbox"
            page.locator('[data-field="place"]').click()
            page.get_by_role("radio", name="Haus").check()
            page.get_by_role("button", name="Save").click()
            page.get_by_text("Saved.").wait_for()
            assert value(page, "place") == "Haus\nDropbox"
            page.locator("#letter-facts [data-refile]").click()
            page.get_by_text("The letter is being filed again.").wait_for()
            assert not refile.called  # it can still be taken back
            page.get_by_role("link", name="All details").click()
            page.wait_for_url("**?ui=classic")
            assert refile.called
        assert [body for _, body in calls] == [{"bereich": "Haus"}, None]

    def test_give_to_somebody_waits_and_can_be_taken_back(self, client, db_session, tribe, browser):
        file_id = letter(db_session)
        calls: list = []
        with signed_in(client, "anna"), patch("app.api.document_transfer.after_commit", return_value=0):
            page = show(client, browser, file_id, calls)
            for _ in range(2):
                page.locator('[data-field="person"]').click()
                page.locator("[data-receiver]", has_text="Ben").click()
                page.get_by_text("The letter goes to Ben Sonntag.").wait_for()
                assert value(page, "person").endswith("Ben Sonntag")
                assert not calls
                if _ == 0:
                    page.get_by_role("button", name="Undo").click()
                    page.get_by_text("Taken back").wait_for()
                    assert value(page, "person").endswith("Anna Sonntag")
            page.locator("#letter-back").click()
            page.wait_for_url("**/files")
        assert calls[0][1]["visibility"] == "tribe" and len(calls) == 1
        assert get(db_session, FileRecord, file_id).owner_id == "ben"

    def test_a_private_letter_stays_private_and_leaves(self, client, db_session, tribe, browser):
        file_id = letter(db_session, is_private=True)
        with signed_in(client, "anna"), patch("app.api.document_transfer.after_commit", return_value=0):
            page = show(client, browser, file_id)
            page.locator('[data-field="person"]').click()
            page.get_by_text("Only they can read it then").wait_for()
            page.locator("[data-receiver]").click()
            page.evaluate("window.ui.notice('')")  # the time to take it back is over
            page.wait_for_url("**/files", timeout=20_000)  # two pages load; CI once took 5 s for one
        record = get(db_session, FileRecord, file_id)
        assert (record.owner_id, record.is_private) == ("ben", True)

    def test_a_personal_letter_does_not_become_visible_to_the_tribe(self, client, db_session, tribe):
        file_id = make_letter(db_session, "anna", "Eigener Brief")
        with signed_in(client, "anna"):
            html = client.get(f"/files/{file_id}").text
        data = json.loads(re.search(r'id="letter-data">(.*?)</script>', html, re.S)[1])
        assert [(one["id"], one["tribe"], one["visibility"]) for one in data["receivers"]] == [
            ("ben", "sonntag", "private")
        ]

    @pytest.mark.parametrize("width", [320, 390, 768, 1280])
    def test_fits_and_can_be_touched(self, client, db_session, tribe, browser, width):
        name = "Rindfleischetikettierungsüberwachungsaufgabenübertragungsgesetz"
        detail = json.dumps({"page_count": 3})
        file_id = letter(db_session, metadata={**METADATA, "absender": name}, page_completeness_detail=detail)
        db_session.get(FileRecord, file_id).document_title = name
        db_session.commit()
        payment(db_session, file_id)
        task(db_session, file_id, name)
        with signed_in(client, "anna", "de"):
            page = show(client, browser, file_id, viewport={"width": width, "height": 800})
            for opened in ("", "place", "person", "sender"):
                if opened:
                    page.locator(f'[data-field="{opened}"]').click()
                assert page.evaluate("document.documentElement.scrollWidth") <= width
                small = page.evaluate(
                    """[...document.querySelectorAll('main a, main button, dialog[open] :is(a, button, input)')]
                    .filter(e => e.offsetParent && !e.matches('.choice input'))
                    .map(e => [e.textContent.trim().slice(0, 30), e.getBoundingClientRect()])
                    .filter(([, r]) => r.width < 44 || r.height < 44).map(([name]) => name)"""
                )
                assert not small
                if opened:
                    page.keyboard.press("Escape")
            page.get_by_role("button", name="Nächste Seite").click()
            page.get_by_text("Seite 2 von 3").wait_for()
            assert not page.problems
