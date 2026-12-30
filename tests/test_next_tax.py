"""Tax year and "what is coming up" of the new interface (#1861): same numbers as the classic pages, and ways back."""

import datetime as dt
import json
import re

import pytest

from app.config import settings
from app.models import Contract, DocumentFact, FileShare, TaxExport, TaxItem
from app.utils.encryption import encrypt_value
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

YEAR = 2025
TAX = f"/tax/{YEAR}"
TODAY = dt.date.today()

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr("app.utils.upcoming.cache_get", lambda key: None)
    monkeypatch.setattr("app.api.tax_items.queue_sidecar_refresh", lambda *args: None)
    monkeypatch.setattr("app.api.tax_items.queue_after_confirm", lambda *args: None)
    monkeypatch.setattr("app.api.tax_folder.queue_after_confirm", lambda *args: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _receipt(
    db,
    title: str,
    category: str = "donations",
    owner: str = "anna",
    private: bool = True,
    sender: str = "Animal Shelter",
    **fields,
) -> int:
    """Create a letter with an entry for the tax return and return the id of the entry."""
    letter = make_letter(
        db,
        owner,
        title,
        "sonntag" if owner in ("anna", "ben") else "other",
        is_private=private,
        ai_metadata=json.dumps({"title": title, "absender": sender, "correspondent": sender, "date": f"{YEAR}-05-12"}),
    )
    item = TaxItem(
        **{
            "file_id": letter,
            "owner_id": owner,
            "person_owner_id": owner,
            "tax_year": YEAR,
            "category": category,
            "status": "suggested",
            "source": "ai",
            **fields,
        }
    )
    db.add(item)
    db.commit()
    return int(item.id)


def _share(db, item: int, owner: str) -> None:
    letter = db.get(TaxItem, item).file_id
    db.add(FileShare(file_id=letter, owner_id=owner, shared_with_user_id="anna", role="viewer"))
    db.commit()


def _fact(db, label: str, days: int | None = 3, owner: str = "anna", kind: str = "payment_due", **fields) -> int:
    letter = make_letter(db, owner, f"Letter about {label}", is_private=True)
    due = None if days is None else TODAY + dt.timedelta(days=days)
    fact = DocumentFact(
        **{
            "file_id": letter,
            "owner_id": owner,
            "kind": kind,
            "due_date": due,
            "label": label,
            "source": "ai",
            **fields,
        }
    )
    db.add(fact)
    db.commit()
    return int(fact.id)


def _open(client, path: str, user: str = "anna", **options) -> str:
    with signed_in(client, user, **options):
        answer = client.get(path)
    assert answer.status_code == 200
    return " ".join(answer.text.split())


def _row(db, model, row_id: int):
    db.expire_all()
    return db.get(model, row_id)


# ── The tax year ──


def test_tax_shows_the_numbers_of_the_classic_page(client, db_session, tribe):
    _receipt(db_session, "Donation", amount_cents=12000, status="confirmed")
    _receipt(db_session, "Second donation", amount_cents=3050, status="confirmed", share_percent=50)
    _receipt(db_session, "Third donation", amount_cents=99900)
    _receipt(db_session, "Not for tax", amount_cents=700, status="rejected")
    _receipt(db_session, "Plumber", "household_services", amount_cents=20000)
    with signed_in(client, "anna"):
        classic = client.get(f"/api/tax-folder?year={YEAR}").json()
    sums = {group["category"]: (group["count"], group["confirmed_cents"]) for group in classic["categories"]}
    assert sums == {"donations": (3, 13525), "household_services": (1, 0)}
    assert len(classic["to_check"]) == 2

    html = _open(client, TAX)
    assert "2 receipts are ready" in html
    assert "3 receipts, 135.25 €, 1 not checked" in html
    assert "1 receipt, 1 not checked" in html
    assert "Not for tax" not in html
    assert "All {count} are right" in html
    data = json.loads(re.search(r'id="tax-data">(.*?)</script>', html).group(1))
    assert {one["title"] for one in data["questions"]} == {"Third donation", "Plumber"}
    assert 'id="taxFolder"' not in html


def test_nobody_sees_the_tax_of_others(client, db_session, tribe):
    _receipt(db_session, "Private receipt of Ben", owner="ben")
    _receipt(db_session, "Receipt of Zoe", owner="zoe", private=False)
    html = _open(client, TAX)
    assert "Private receipt" not in html and "Receipt of Zoe" not in html
    assert f"Nothing for {YEAR} yet" in html
    assert "Receipt of Zoe" not in _open(client, f"{TAX}?person=zoe")


def test_a_reader_is_not_asked(client, db_session, tribe):
    item = _receipt(db_session, "Shared receipt", owner="zoe", private=False)
    _share(db_session, item, "zoe")
    html = _open(client, TAX)
    assert "Shared receipt" in html
    assert '"questions": []' in html
    assert "data-change=" not in html


def test_people_and_years(client, db_session, tribe):
    _receipt(db_session, "Of Anna")
    item = _receipt(db_session, "Of Ben", owner="ben", private=False)
    _share(db_session, item, "ben")
    _receipt(db_session, "Older", tax_year=2023)
    html = _open(client, TAX)
    assert f'href="{TAX}?person=ben">Ben</a>' in html
    assert 'href="/tax/2023?person=anna"' in html
    assert "Of Anna" in html and ">Of Ben<" not in html
    assert ">Of Ben<" in _open(client, f"{TAX}?person=ben")


def test_hint_is_careful_and_leads_somewhere(client, db_session, tribe):
    _receipt(db_session, "Wages", "wage_statement", tax_year=YEAR - 1, status="confirmed")
    _receipt(db_session, "Donation")
    html = _open(client, TAX)
    assert "The wage tax statement may still be missing" in html
    assert re.search(r'class="warn".*?<a href="/upload', html)


def test_classic_stays_and_a_wrong_year_does_not_break(client, db_session, tribe):
    for path in (f"{TAX}?ui=classic", "/upcoming?ui=classic"):
        assert "next/tax.js" not in _open(client, path) and "next/upcoming.js" not in _open(client, path)
    assert "next/tax.js" not in _open(client, TAX, interface="classic")
    with signed_in(client, "anna"):
        assert client.get("/tax/99999").status_code == 200


def test_menu_follows_the_feature(client, tribe, monkeypatch):
    html = _open(client, "/")
    assert 'href="/upcoming"' in html and 'href="/tax"' in html
    monkeypatch.setattr(settings, "feature_tax_and_deadlines", False)
    html = _open(client, "/")
    assert 'href="/upcoming"' not in html and 'href="/tax"' not in html


def test_questions_in_the_browser(client, db_session, tribe, browser):
    first = _receipt(db_session, "Alpha", amount_cents=1000, sender="Alpha e.V.")
    second = _receipt(db_session, "Beta", amount_cents=2000, sender="Beta e.V.")
    third = _receipt(db_session, "Gamma", amount_cents=3000, sender="Gamma e.V.")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(address + TAX)
        by_title = {"Alpha": first, "Beta": second, "Gamma": third}

        def asked() -> str:
            return page.locator("#check-letter strong").inner_text()

        # Yes, and back: nothing was sent.
        title = asked()
        page.locator('[data-answer="yes"]').click()
        assert asked() != title
        page.get_by_role("button", name="Undo").click()
        assert asked() == title
        assert _row(db_session, TaxItem, by_title[title]).status == "suggested"

        # The next answer sends the one before; the numbers follow.
        page.locator('[data-answer="yes"]').click()
        other = asked()
        page.locator('[data-answer="other"]').click()
        page.locator('#where-list [data-category="household_services"]').click()
        page.get_by_text("1 receipt is ready").wait_for()
        assert _row(db_session, TaxItem, by_title[title]).status == "confirmed"

        # Leaving the page sends the last answer.
        page.locator('.line[href="/receipts"], a[href="/receipts"]').first.click()
        page.wait_for_url("**/receipts/**")
        changed = _row(db_session, TaxItem, by_title[other])
        assert (changed.status, changed.category) == ("confirmed", "household_services")

        # A sorted letter can be corrected.
        page.goto(address + TAX)
        page.locator('[data-group="household_services"] summary').click()
        page.locator(f'[data-change="{by_title[other]}"]').click()
        page.locator('#where-list [data-category=""]').click()
        page.goto(address + "/upcoming")
        page.goto(address + TAX)
        assert page.locator('[data-group="household_services"]').count() == 0
        assert _row(db_session, TaxItem, by_title[other]).status == "rejected"


def test_one_answer_for_several_letters_of_one_sender(client, db_session, tribe, browser):
    ids = {
        title: _receipt(db_session, title, "business_expense", sender="Office Shop GmbH")
        for title in ("Paper", "Pens", "Desk", "Lamp")
    }
    other = _receipt(db_session, "Something else", "health", sender="Pharmacy")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(address + TAX)
        title = page.locator("#check-letter strong").inner_text()
        assert title in ids  # the sender with the most open letters comes first
        page.locator('[data-answer="other"]').click()
        page.locator('#where-list [data-category="work_expenses"]').click()
        page.get_by_text("3 more like this from Office Shop GmbH").wait_for()
        rest = [one for one in ids if one != title]
        page.get_by_role("checkbox", name=rest[0]).uncheck()
        page.get_by_role("button", name="Yes, these 2 too").click()

        # Undo brings them back; the first answer has been sent.
        page.get_by_role("button", name="Undo").click()
        assert page.locator("#check-letter strong").inner_text() in rest
        page.get_by_text("1 receipt is ready").wait_for()
        assert _row(db_session, TaxItem, ids[rest[1]]).status == "suggested"

        page.goto(address + TAX)
        page.locator('[data-answer="other"]').click()
        page.locator('#where-list [data-category="work_expenses"]').click()
        page.get_by_role("button", name="Yes, these 2 too").click()
        page.locator('a[href="/receipts"]').first.click()
        page.wait_for_url("**/receipts/**")
    db_session.expire_all()
    assert {(i.status, i.category) for i in db_session.query(TaxItem).filter(TaxItem.id.in_(ids.values()))} == {
        ("confirmed", "work_expenses")
    }
    assert _row(db_session, TaxItem, other).status == "suggested"


def test_a_letter_that_hardly_belongs_there_says_why(client, db_session, tribe, browser):
    item = _receipt(
        db_session,
        "Phone bill",
        "business_expense",
        advice="ai",
        advice_out=True,
        advice_reason="<b>You left it out</b>",
    )
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(address + TAX)
        page.get_by_text("Leave it out?").wait_for()
        assert page.locator("#check-why").inner_text() == "<b>You left it out</b>"
        page.locator('[data-answer="no"]').click()  # it belongs somewhere, so the page asks where
        assert page.locator("#where").is_visible()
        page.keyboard.press("Escape")
        page.locator('[data-answer="yes"]').click()
        page.locator('a[href="/receipts"]').first.click()
        page.wait_for_url("**/receipts/**")
    assert _row(db_session, TaxItem, item).status == "rejected"


def test_new_suggestions_arrive_while_the_page_is_open(client, db_session, tribe, browser):
    from app.models import TaxReview

    _receipt(db_session, "Alpha", "health", sender="One")
    second = _receipt(db_session, "Beta", "health", sender="Two")
    review = TaxReview(owner_id="anna", person_owner_id="anna", tax_year=YEAR, answers=10, state="pending")
    db_session.add(review)
    db_session.commit()
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(address + TAX)
        page.get_by_text("looked at again with your answers").wait_for()
        item = db_session.get(TaxItem, second)
        item.category, item.advice, item.advice_reason = "travel", "ai", "Like the train tickets"
        review.state = "done"
        db_session.commit()
        page.wait_for_function("document.getElementById('reviewing').textContent === ''")
        page.locator('[data-group="travel"]').wait_for()  # the fresh page has been taken over
        page.locator('[data-answer="yes"]').click()
        page.get_by_text("Like the train tickets").wait_for()
        assert "Travel expenses" in page.locator("#check-question").inner_text()


def test_accepting_all_asks_first(client, db_session, tribe, browser):
    ids = [_receipt(db_session, title) for title in ("Alpha", "Beta")]
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(address + TAX)
        page.get_by_role("button", name="All 2 are right").click()
        assert page.locator("#all-title").inner_text() == "Accept all 2?"
        assert _row(db_session, TaxItem, ids[0]).status == "suggested"
        page.locator("#all-yes").click()
        page.get_by_text("2 receipts are ready").wait_for()
        assert {_row(db_session, TaxItem, one).status for one in ids} == {"confirmed"}


def test_receipts_come_in_blocks_of_ten(client, db_session, tribe, browser):
    ids = [_receipt(db_session, f"Receipt {number}", sender=f"Sender {number}") for number in range(23)]

    def confirmed() -> int:
        db_session.expire_all()
        return sum(db_session.get(TaxItem, one).status == "confirmed" for one in ids)

    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.add_init_script(
            "window.ends = []; document.addEventListener('round:end', (event) => window.ends.push(event.detail));"
        )
        page.goto(address + TAX)
        said = page.locator("#check-progress strong")
        assert said.inner_text() == "0 of 10 done" and "23" not in page.locator("#check").inner_text()
        for _ in range(7):
            page.locator('[data-answer="yes"]').click()
        assert said.inner_text() == "7 of 10 done"
        assert page.locator("#check-progress span").inner_text() == "3 to go"

        # The block goes on after a pause, and only the rest of it is accepted together.
        page.locator('a[href="/receipts"]').first.click()
        page.wait_for_url("**/receipts/**")
        page.goto(address + TAX)
        assert said.inner_text() == "7 of 10 done"
        page.get_by_role("button", name="All 3 are right").click()
        page.locator("#all-yes").click()
        page.locator("#check-done").wait_for()
        assert confirmed() == 10
        page.wait_for_function("window.ends.length === 1")
        assert page.evaluate("window.ends[0].year") == YEAR

        # The last answer of a block can still be taken back.
        page.get_by_role("button", name="Next 10").click()
        assert said.inner_text() == "0 of 10 done"
        for _ in range(10):
            page.locator('[data-answer="yes"]').click()
        assert page.get_by_role("button", name="Next 3").is_visible()
        page.get_by_role("button", name="Undo").click()
        assert said.inner_text() == "9 of 10 done"


def test_letters_answered_together_count_in_the_block(client, db_session, tribe, browser):
    for number in range(8):
        _receipt(db_session, f"Same {number}", sender="Office Shop GmbH")
    for number in range(6):
        _receipt(db_session, f"Other {number}", sender=f"Sender {number}")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.add_init_script("window.ends = 0; document.addEventListener('round:end', () => { window.ends += 1; });")
        page.goto(address + TAX)
        said = page.locator("#check-progress strong")
        page.locator('[data-answer="yes"]').click()
        assert said.inner_text() == "1 of 10 done"
        page.locator("#alike-yes").click()
        assert said.inner_text() == "8 of 10 done"
        page.get_by_role("button", name="Undo").click()
        assert said.inner_text() == "1 of 10 done"
        page.locator('[data-answer="yes"]').click()
        page.locator("#alike-yes").click()
        page.get_by_role("button", name="All 2 are right").click()
        page.locator("#all-yes").click()
        page.locator("#check-done").wait_for()
        page.wait_for_function("window.ends === 1")
        page.get_by_role("button", name="Next 4").click()
        assert said.inner_text() == "0 of 4 done"


def test_handover_makes_no_link_unasked(client, db_session, tribe, browser, monkeypatch, tmp_path):
    _receipt(db_session, "Alpha", status="confirmed")

    def build(export_id: int, *args, **kwargs) -> None:
        folder = tmp_path / "folder.zip"
        folder.write_bytes(b"PK")
        db_session.query(TaxExport).filter_by(id=export_id).update({"status": "ready", "file_path": str(folder)})
        db_session.commit()

    monkeypatch.setattr("app.tasks.tax_export.build_tax_export.delay", build)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(address + TAX)
        page.get_by_role("button", name="Prepare the handover").click()
        page.get_by_role("button", name="Make the folder").click()
        page.locator("#handover-get").wait_for()
        export = db_session.query(TaxExport).one()
        assert page.locator("#handover-get").get_attribute("href").endswith(f"/{export.id}/download")
        assert export.share_token_hash is None
        page.locator("#handover-link").click()
        page.locator("#handover-share").wait_for()
        assert "/tax-export/" in page.locator("#handover-share input").input_value()


# ── What is coming up ──


def test_coming_up_matches_the_classic_list(client, db_session, tribe):
    _fact(db_session, "Late bill", -2, amount_cents=8420, currency="EUR")
    _fact(db_session, "Parents' evening", 2, kind="appointment")
    _fact(db_session, "No date", None, kind="deadline")
    _fact(db_session, "Finished", 1, status="done")
    _fact(db_session, "Secret of Ben", 1, owner="ben")
    db_session.add(Contract(owner_id="anna", provider="Power", provider_key="power", status="active",
                            price_cents=1200, currency="EUR", period="month"))  # fmt: skip
    db_session.commit()
    html = _open(client, "/upcoming")
    with signed_in(client, "anna"):
        classic = client.get("/api/facts?status=open").json()
    assert classic["total"] == 3 == html.count("data-fact=")
    assert "84.20 €" in html and "Overdue" in html
    assert "Secret of Ben" not in html and "Finished" not in html
    assert "1 is running, 12.00 € a month" in html
    done = _open(client, "/upcoming?status=done")
    assert "Finished" in done and "No date" not in done and "Open again" in done


def test_more_than_one_page(client, db_session, tribe, monkeypatch):
    monkeypatch.setattr("app.views.next_tax.PAGE_SIZE", 2)
    for number in range(3):
        _fact(db_session, f"Bill {number}", number)
    html = _open(client, "/upcoming")
    assert html.count("data-fact=") == 2 and "?offset=2" in html
    last = _open(client, "/upcoming?offset=2")
    assert last.count("data-fact=") == 1 and "Show more" not in last


def test_done_undo_and_open_again(client, db_session, tribe, browser):
    bill = _fact(db_session, "Bill", 1)
    evening = _fact(db_session, "Evening", 2, kind="appointment")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 360, "height": 800}).new_page()
        page.goto(address + "/upcoming")
        page.get_by_role("button", name="Paid: Bill").click()
        assert not page.locator(f'[data-fact="{bill}"]').is_visible()
        page.get_by_role("button", name="Undo").click()
        assert page.locator(f'[data-fact="{bill}"]').is_visible()
        assert _row(db_session, DocumentFact, bill).status == "open"

        page.get_by_role("button", name="Paid: Bill").click()
        page.get_by_role("button", name="Evening does not matter").click()
        assert page.get_by_text("Nothing is coming up.").is_visible()
        page.locator('a[href="/upcoming?status=done"]').click()
        page.wait_for_url("**status=done")
        assert _row(db_session, DocumentFact, bill).status == "done"
        assert _row(db_session, DocumentFact, evening).status == "dismissed"

        page.get_by_role("button", name="Open again: Bill").click()
        page.locator('a.back[href="/upcoming"]').click()
        page.locator(f'[data-fact="{bill}"]').wait_for()
        assert _row(db_session, DocumentFact, bill).status == "open"


def test_what_is_due_comes_in_blocks_of_ten(client, db_session, tribe, browser):
    ids = [_fact(db_session, f"Bill {number:02}", number % 7, amount_cents=100, currency="EUR") for number in range(12)]
    later = _fact(db_session, "Next year", 400)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(address + "/upcoming")
        said, lines = page.locator("#due-progress strong"), page.locator('[data-group="this_week"] li:visible')
        assert said.inner_text() == "0 of 10 done" and lines.count() == 10
        for _ in range(7):
            lines.first.locator('[data-status="done"]').click()
        assert said.inner_text() == "7 of 10 done" and lines.count() == 3
        assert page.locator('[data-group="this_week"] [data-count]').inner_text() == "3"

        # What lies further down in the list is no part of the block, and the block goes on after a pause.
        page.locator('[data-group="later"] summary').first.click()
        page.locator(f'[data-fact="{later}"] [data-status="done"]').click()
        assert said.inner_text() == "7 of 10 done"
        page.locator('a[href="/upcoming?status=done"]').click()
        page.wait_for_url("**status=done")
        page.goto(address + "/upcoming")
        assert said.inner_text() == "7 of 10 done" and lines.count() == 3

        # A question about one bill finds it, however far down the list it is.
        last = db_session.query(DocumentFact).filter_by(status="open").order_by(DocumentFact.due_date.desc()).first().id
        page.goto(f"{address}/upcoming?pay={last}")
        page.locator("#pay[open]").wait_for()
        page.keyboard.press("Escape")
        assert page.locator(f'[data-fact="{last}"]').is_visible() and lines.count() == 3

        for _ in range(3):
            lines.first.locator('[data-status="done"]').click()
        page.get_by_text("This block is finished").wait_for()
        assert lines.count() == 0
        page.get_by_role("button", name="Undo").click()
        assert said.inner_text() == "9 of 10 done" and lines.count() == 1
        lines.first.locator('[data-status="done"]').click()
        page.get_by_role("button", name="Next 2").click()
        page.get_by_text("0 of 2 done").wait_for()
        assert lines.count() == 2
    db_session.expire_all()
    assert sum(db_session.get(DocumentFact, one).status == "done" for one in ids) == 10


def test_paying_shows_the_values_and_changes_nothing(client, db_session, tribe, browser):
    values = {"amount_cents": 8420, "currency": "EUR", "payee": "Power Company"}
    bill = _fact(db_session, "Bill", 1, iban=encrypt_value("DE89370400440532013000"), **values)
    _fact(db_session, "Without account", 2, **values)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(address + "/upcoming")
        page.get_by_role("button", name="Pay: Bill").click()
        page.locator("#pay[open]").wait_for()
        shown = page.locator("#pay").inner_text()
        assert "Power Company" in shown and "DE89" in shown and "84.20 €" in shown
        assert page.locator("#pay-code").is_visible()
        page.keyboard.press("Escape")
        page.get_by_role("button", name="Pay: Without account").click()
        page.locator("#pay-why").wait_for()
        assert not page.locator("#pay-code").is_visible()
        assert "DE89" not in page.locator("#pay").inner_text()
        page.keyboard.press("Escape")
        page.goto(f"{address}/upcoming?pay={bill}")  # from the question about this bill
        page.locator("#pay[open]").wait_for()
        assert "DE89" in page.locator("#pay").inner_text()
        assert _row(db_session, DocumentFact, bill).status == "open"


@pytest.mark.parametrize("path", [TAX, "/upcoming"])
@pytest.mark.parametrize("width", [360, 390, 768, 1280])
def test_fits_and_can_be_hit(client, db_session, tribe, browser, path, width):
    long = "Donaudampfschifffahrtsgesellschaftskapitänsrente of the year and a half"
    _receipt(db_session, long, amount_cents=123456789)
    _receipt(db_session, "Second", "household_services", status="confirmed", amount_cents=100)
    _receipt(db_session, "Older", tax_year=2023)
    _fact(db_session, long, -1, amount_cents=123456789, currency="EUR")
    _fact(db_session, "Short", None, kind="deadline")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}).new_page()
        page.goto(address + path)
        page.locator("details").evaluate_all("all => all.forEach((one) => { one.open = true; })")
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        small = page.locator("main a, main button, main summary").evaluate_all(
            """all => all.filter((one) => one.offsetParent).map((one) => [one.outerHTML.slice(0, 90),
                one.getBoundingClientRect()]).filter(([, box]) => box.height < 43.5 || box.width < 43.5)
                .map(([html]) => html)"""
        )
        assert small == []
