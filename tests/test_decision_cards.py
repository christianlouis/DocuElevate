"""Decision cards: what each answer does, when one is recommended, and the page in both interfaces."""

import json
import re
from datetime import date, datetime, timezone

import pytest

from app.config import settings
from app.models import (
    AttentionItem,
    DocumentFact,
    DocumentReference,
    DocumentReviewItem,
    DocumentSplitProposal,
    FileProcessingStep,
    FileRecord,
    InboundMail,
    UserIntegration,
)
from app.utils import attention_items as ai
from app.utils.attention_feed import feed_entry
from app.utils.decision_cards import _BUILDERS
from app.utils.i18n import translate
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

CARDS = "/attention/cards"
DETAILS = {"absender": "Stadtwerke", "date": "2026-11-03", "document_type": "Invoice"}


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")


def _review(db, title="Power bill", owner="anna", details=DETAILS, reason="x", **fields) -> AttentionItem:
    letter = make_letter(db, owner, title, ai_metadata=json.dumps(details), protection_level="A", **fields)
    db.add(DocumentReviewItem(file_id=letter, reason=reason, status="pending", created_by="system"))
    db.commit()
    return ai.produce_pending_review(db, db.get(FileRecord, letter))


def _question(db, owner="anna", **context) -> AttentionItem:
    options = [{"key": "a1", "label": "For work"}, {"key": "a2", "label": "Private"}]
    item = ai.open_item(
        db,
        kind=ai.KIND_AGENT_QUESTION,
        owner_id=owner,
        file_id=None,
        question="What was the drill for?",
        options=options,
        context=context,
    )
    item.agent_name = "Claude"
    db.commit()
    return item


def _card(db, item, locale="en") -> dict:
    card = feed_entry(db, item, locale)
    return card | {"effects": {option["key"]: option["consequence"] for option in card["options"]}}


def _open(client, path=CARDS, user="anna", **options) -> str:
    with signed_in(client, user, **options):
        answer = client.get(path)
    assert answer.status_code == 200
    return answer.text


# -- what a card says ----------------------------------------------------------


def test_every_kind_of_question_has_its_words():
    assert set(_BUILDERS) == set(ai.KINDS)


@pytest.mark.parametrize(
    ("details", "reason", "why"),
    [
        (DETAILS, "x", "hardly any text"),
        (DETAILS, "text_unreadable", "hardly be read"),
        ({"absender": "Stadtwerke"}, "x", "No date"),
        ({"date": "2026-11-03"}, "x", "No sender"),
    ],
)
def test_details_are_only_recommended_for_correction_when_something_is_missing(db_session, details, reason, why):
    card = _card(db_session, _review(db_session, details=details, reason=reason))
    assert card["recommended"] == (None if details == DETAILS and reason == "x" else "open_web")
    assert why in card["reason"]
    assert all(card["effects"].values())
    if details == DETAILS:
        assert "From Stadtwerke" in card["background"] and "Invoice" in card["background"]


@pytest.mark.parametrize(("parts", "words"), [([(0, 5), (6, 11)], "a minute later"), ([(0, 11)], "stays one document")])
def test_a_split_verdict_says_whether_the_scan_is_split(db_session, parts, words):
    scan = make_letter(db_session, "anna", "Scan")
    data = {"parts": [{"start_page": a, "end_page": b} for a, b in parts], "apply_failed": True}
    row = {"status": "needs_review", "detector_version": 1, "page_count": 12, "part_count": len(parts)}
    db_session.add(DocumentSplitProposal(file_id=scan, parts=json.dumps(data), **row))
    card = _card(db_session, ai.produce_split(db_session, scan))
    assert card["background"].startswith(f"Pages: 12 · Letters found: {len(parts)} · The last attempt")
    assert words in card["effects"]["correct"] and card["recommended"] is None


@pytest.mark.parametrize(
    ("error", "recommended"),
    [("401 Unauthorized", "open_web"), ("Connection timed out", "retry"), ("Something odd", None)],
)
def test_sending_again_is_only_recommended_when_it_can_help(db_session, error, recommended):
    letter = make_letter(db_session, "anna", "Letter")
    place = UserIntegration(
        owner_id="anna", direction="DESTINATION", integration_type="DROPBOX", name="My Dropbox", config="{}"
    )
    db_session.add(place)
    db_session.flush()
    step = f"upload_to_user_integration_{place.id}"
    db_session.add(FileProcessingStep(file_id=letter, step_name=step, status="failure", error_message=error))
    db_session.commit()
    card = _card(db_session, ai.produce_delivery(db_session, letter, step))
    assert "My Dropbox" in card["background"]
    assert card["recommended"] == recommended and card["reason"]


def test_a_bill_says_that_nothing_is_paid(db_session):
    letter = make_letter(db_session, "anna", "Bill")
    fact = DocumentFact(
        file_id=letter,
        kind="payment",
        label="Bill",
        due_date=date(2026, 12, 30),
        amount_cents=8940,
        currency="EUR",
        payee="Stadtwerke",
    )
    db_session.add(fact)
    db_session.commit()
    card = _card(db_session, ai.produce_fact_due(db_session, fact, db_session.get(FileRecord, letter)))
    assert "89.40 EUR" in card["background"] and "Stadtwerke" in card["background"]
    assert "does not pay" in card["effects"]["done"] and card["recommended"] is None


@pytest.mark.parametrize(("hold", "recommended"), [("unknown_sender", None), ("suspicious", "reject")])
def test_only_suspicious_mail_is_recommended_for_rejection(db_session, monkeypatch, hold, recommended):
    mail = type("Mail", (), {"hold_reason": hold, "received_at": None, "raw_path": None})()
    monkeypatch.setattr(db_session, "get", lambda model, key: mail if model is InboundMail else None)
    item = AttentionItem(kind=ai.KIND_MAIL, owner_id="anna", question="?", options="[]", context='{"mail_id": 1}')
    details = _BUILDERS[ai.KIND_MAIL](db_session, item, None, "en")
    assert details.recommended == recommended and bool(details.reason) == bool(recommended)
    assert set(details.consequences) == {"allow", "once", "reject"}


@pytest.mark.parametrize(("text", "recommended"), [("Dear Ben Sonntag, your bill", True), ("Dear customer", False)])
def test_a_person_is_only_recommended_with_a_sign_on_the_letter(db_session, text, recommended):
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    letter = make_letter(
        db_session,
        None,
        "Whose?",
        "sonntag",
        assignment_pending=True,
        tribe_intake=True,
        is_private=True,
        ocr_text=text,
    )
    item = ai.produce_assign(db_session, db_session.get(FileRecord, letter))
    db_session.commit()
    card = _card(db_session, item)
    names = {option["key"]: option["label"] for option in card["options"]}
    assert (names.get(card["recommended"]) == "Ben Sonntag") is recommended
    assert ("did not recognize anybody" in card["reason"]) is not recommended


def test_the_effect_on_a_tax_entry_is_never_in_the_words_of_the_assistant(db_session):
    item = _question(
        db_session,
        tax_item_id=1,
        tax={"a1": {"counts": True, "purpose": "business", "share_percent": 50}},
        consequences={"a1": "Nothing happens", "a2": "Nothing happens"},
        recommended="a1",
        reason="You bought it for a customer.",
    )
    card = _card(db_session, item)
    assert "Confirms the tax entry" in card["effects"]["a1"] and "50" in card["effects"]["a1"]
    assert card["effects"]["a2"] == "The tax entry stays as it is."
    assert (card["recommended"], card["reason"]) == ("a1", "You bought it for a customer.")


# -- the page ------------------------------------------------------------------


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_the_page_shows_all_cards_or_one_kind(client, db_session, interface):
    _review(db_session, details={"absender": "Stadtwerke"})
    _question(db_session, consequences={"a1": "<b>Counts</b>"})
    html = _open(client, interface=interface)
    assert ("/static/next/app.css" in html) is (interface == "next")
    assert html.count("data-item=") == 2 and "2 questions left in this round" in html
    assert "Not found. Leave it empty" in html and 'href="/files/1"' in html
    assert "&lt;b&gt;Counts&lt;/b&gt;" in html and "<b>Counts</b>" not in html
    only = _open(client, f"{CARDS}?kind=review", interface=interface)
    assert only.count("data-item=") == 1 and 'href="/attention/review"' in only
    assert _open(client, f"{CARDS}?kind=nonsense", interface=interface).count("data-item=") == 2


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_the_page_counts_the_round_and_links_each_kind(client, db_session, interface):
    _review(db_session)
    _review(db_session, "Second", details={**DETAILS, "absender": "Somebody else"})
    _question(db_session)
    _review(db_session, "Not mine", owner="ben")
    html = _open(client, interface=interface)
    assert "3 questions left in this round" in html and "0 of 3 done" in html
    assert re.findall(r'href="/attention/cards\?kind=(\w+)"', html) == ["review", "agent_question"]
    only = _open(client, f"{CARDS}?kind=agent_question", interface=interface)
    assert "1 question left in this round<" in only and "Show the other kinds" in only


def test_every_kind_of_question_has_a_name_for_the_counter():
    for kind in ai.KINDS:
        assert translate(f"decision_cards.kind.{kind}", "en") != f"decision_cards.kind.{kind}"


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_nothing_to_decide(client, db_session, interface):
    html = _open(client, interface=interface)
    assert "Nothing left to decide" in html and "data-item=" not in html


@pytest.mark.security
def test_cards_belong_to_the_person_and_to_the_tribe(client, db_session):
    """Neither a member of the same Tribe nor the admin of another one sees them."""
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "montag", {"mia": "Mia"}, admin="mia")
    mine = _review(db_session, "SECRET-TITLE", tribe_id="sonntag")
    whose = make_letter(
        db_session, None, "WHOSE-TITLE", "sonntag", assignment_pending=True, tribe_intake=True, is_private=True
    )
    ai.produce_assign(db_session, db_session.get(FileRecord, whose))
    db_session.commit()
    assert _open(client).count("data-item=") == 2
    for other in ("ben", "mia"):
        html = _open(client, f"{CARDS}?first={mine.id}", user=other)
        assert "data-item=" not in html and "SECRET-TITLE" not in html and "WHOSE-TITLE" not in html


def _pair(db, protection="A", **other) -> tuple[int, int, AttentionItem]:
    """Two letters that name the same number, and the question whether they belong together."""
    filler = "Many words about the house. " * 12
    old = make_letter(
        db,
        "anna",
        "Audit papers",
        ai_metadata=json.dumps({"absender": "Muster GmbH"}),
        ocr_text=filler + "The heating bill R 2502-135 was charged twice. " + filler,
        **{"protection_level": protection, **other},
    )
    new = make_letter(
        db, "anna", "Invitation", ai_metadata=json.dumps({"absender": "Verwaltung"}), protection_level="A",
        ocr_text="Paid back: <b>bill</b> R2502135.",
    )  # fmt: skip
    for letter, day in ((old, date(2025, 12, 13)), (new, date(2026, 11, 27))):
        db.add(
            DocumentReference(
                file_id=letter, owner_id="anna", kind="invoice", value="R2502135", value_key="R2502135", letter_date=day
            )
        )
    context = {"rule": "long_gap", "keys": ["R2502135"], "other": old, "matters": []}
    item = ai.produce_matter(db, db.get(FileRecord, new), context)
    db.commit()
    return old, new, item


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_whether_two_letters_belong_together_shows_both(client, db_session, interface):
    old, new, _ = _pair(db_session)
    html = _open(client, interface=interface)
    assert "Do these two letters belong together?" in html
    for letter in (old, new):
        assert f'href="/files/{letter}"' in html and f"/api/files/{letter}/pages/1/thumbnail" in html
    assert html.index("Audit papers") < html.index("Invitation")  # the older letter first
    assert "The heating bill <mark>R 2502-135</mark> was charged twice." in html
    assert "&lt;b&gt;bill&lt;/b&gt; <mark>R2502135</mark>." in html and "<b>bill</b>" not in html


def test_what_the_ai_thinks_stands_above_the_answers(client, db_session):
    _, _, item = _pair(db_session)
    item.context = json.dumps({**ai.context_of(item), "ai": {"answer": "no", "reason": "Only <b>mentioned</b>."}})
    db_session.commit()
    html = _open(client)
    opinion = "The AI thinks: rather no. Only &lt;b&gt;mentioned&lt;/b&gt;."
    assert html.count(opinion) == 1 and html.index(opinion) < html.index('data-answer="matter_yes"')
    assert html.index('data-answer="matter_yes"') < html.index("decision-best")  # the no is recommended


@pytest.mark.security
def test_a_letter_nobody_may_see_is_not_on_the_card(client, db_session):
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    old, new, item = _pair(db_session, protection="E")
    html = _open(client)  # its owner sees a sensitive letter with its picture, like any other
    assert "Audit papers" in html and "charged twice" in html and f"/files/{old}/pages/1" in html
    db_session.get(FileRecord, old).owner_id = "ben"
    db_session.get(FileRecord, old).is_private = True
    db_session.commit()
    html = _open(client)
    assert (
        "decision-letters" not in html
        and "charged twice" not in html
        and f"/files/{old}" not in html
        and f'href="/files/{new}"' in html
    )


# -- in the browser ------------------------------------------------------------


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


@pytest.fixture
def visit(client, browser):
    """Open the cards against the running app; the clock of the page stands still until the test moves it."""
    with signed_in(client, "anna"), live_app(client) as address:
        context = browser.new_context()
        page = context.new_page()
        page.problems = []
        page.on("pageerror", lambda error: page.problems.append(str(error)))
        page.clock.install()

        def go(path=CARDS):
            page.goto(address + path)
            return page

        yield go
        assert page.problems == []
        context.close()


def _state(db, item_id: int) -> tuple:
    db.expire_all()
    row = db.get(AttentionItem, item_id)
    return row.state, row.answer_key


def test_an_answer_can_be_taken_back_and_is_sent_after_that(visit, db_session):
    first = _review(db_session).id
    second = _review(db_session, "Second", details={**DETAILS, "absender": "Somebody else"}).id  # not one group
    page = visit()
    card = page.locator(f'[data-item="{first}"]')
    card.locator('[data-answer="ok"]').click()
    assert card.locator(".decision-choice").inner_text().startswith("Your choice:")
    assert not card.locator(".decision-open").is_visible()
    assert page.locator("#decisions-left").inner_text() == "1 question left in this round"
    assert page.locator("#decisions-answered").inner_text() == "1 of 2 done"
    assert page.locator("#decisions-bar").evaluate("bar => bar.value") == 1
    card.locator("[data-undo]").click()
    assert page.locator("#decisions-left").inner_text() == "2 questions left in this round"
    assert page.locator("#decisions-answered").inner_text() == "0 of 2 done"
    page.clock.run_for(15000)
    assert card.locator(".decision-open").is_visible() and _state(db_session, first)[0] == "open"

    card.locator('[data-answer="ok"]').click()
    page.mouse.move(0, 0)
    with page.expect_response("**/answer"):
        page.clock.run_for(15000)
    card.get_by_text("Done, the details are confirmed.").wait_for()
    assert _state(db_session, first) == ("answered", "ok")
    assert _state(db_session, second)[0] == "open"


def test_leaving_the_page_sends_what_was_chosen(visit, db_session):
    item = _review(db_session).id
    page = visit()
    page.locator("[data-skip]").first.click()
    assert "Skipped" in page.locator(".decision-choice").inner_text()
    page.locator("#decisions-none a").click()
    page.wait_for_url(lambda url: CARDS not in url)
    # The next page still asks for data, and the app answers with this same session.
    page.wait_for_load_state("networkidle")
    db_session.expire_all()
    row = db_session.get(AttentionItem, item)
    assert row.state == "open" and row.snooze_until.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)


def test_own_words_reach_the_assistant(visit, db_session):
    item = _question(db_session).id
    page = visit()
    page.locator(".decision-own summary").click()
    page.locator(".decision-own textarea").fill("Half <b>and</b> half")
    page.locator(".decision-own button").click()
    assert page.locator(".decision-choice").inner_text() == "Your choice: Half <b>and</b> half"
    with page.expect_response("**/answer"):
        page.locator("#decisions-none a").click()
    db_session.expire_all()
    assert db_session.get(AttentionItem, item).answer_text == "Half <b>and</b> half"


@pytest.mark.parametrize(("status", "again"), [(500, True), (409, False)])
def test_a_failed_answer_opens_the_card_again(visit, db_session, status, again):
    _review(db_session)
    page = visit()
    page.route("**/answer", lambda route: route.fulfill(status=status, body="{}", content_type="application/json"))
    page.locator('[data-answer="ok"]').click()
    page.mouse.move(0, 0)
    page.clock.run_for(15000)
    page.get_by_text("Your answer was not saved." if again else "already settled").wait_for()
    assert page.locator(".decision-open").is_visible() is again


@pytest.mark.parametrize("interface", ["next", "classic"])
@pytest.mark.parametrize("width", [320, 1280])
def test_cards_fit_and_can_be_tapped(client, browser, db_session, interface, width):
    _review(db_session, "Donaudampfschifffahrtsgesellschaftskapitänsversicherungsbestätigung", details={})
    _question(db_session)
    _pair(db_session)
    with signed_in(client, "anna", "de", interface), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}).new_page()
        page.goto(address + CARDS)
        too_wide = page.locator(".decisions *").evaluate_all(
            "all => all.filter(e => e.getBoundingClientRect().right > innerWidth).map(e => e.className)"
        )
        assert too_wide == []
        sizes = page.locator(".decisions :is(a:not([tabindex]), button)").evaluate_all(
            "all => all.filter(e => e.offsetParent).map(e => [e.textContent.trim(), e.getBoundingClientRect().height])"
        )
        assert sizes and [name for name, height in sizes if height < 43.5] == []
        page.context.close()


def _many(db, number: int) -> list[int]:
    """Ask about *number* letters of different senders; the newest is first on the page."""
    letters = [_review(db, f"Letter {n}", details={**DETAILS, "absender": f"Sender {n}"}) for n in range(number)]
    return [int(item.id) for item in reversed(letters)]


def _on_page(page) -> list[int]:
    return page.locator(".decision").evaluate_all("cards => cards.map(card => Number(card.dataset.item))")


def _answer(page, ids: list[int]) -> None:
    for number in ids:
        page.locator(f'[data-item="{number}"] [data-answer="ok"]').click()


def test_a_block_of_ten_is_finished_before_the_next_one_comes(visit, db_session):
    ids = _many(db_session, 24)
    page = visit()
    more = page.locator("#decisions-more a").first
    assert _on_page(page) == ids[:10] and not more.is_visible()
    _answer(page, ids[:7])
    assert page.locator("#decisions-answered").inner_text() == "7 of 10 done"
    assert page.locator("#decisions-left").inner_text() == "3 questions left in this round"
    _answer(page, ids[7:10])
    assert more.inner_text() == "Next 10"
    more.click()
    page.locator(f'[data-item="{ids[10]}"]').wait_for()
    page.wait_for_load_state("networkidle")  # the page and this test share one database session
    assert _on_page(page) == ids[10:20]
    assert {_state(db_session, number) for number in ids[:10]} == {("answered", "ok")}
    assert page.locator("#decisions-answered").inner_text() == "0 of 10 done"
    assert page.evaluate("document.activeElement.id") == f"decision-{ids[10]}"
    _answer(page, ids[10:20])
    assert more.inner_text() == "Next 4"
    more.click()
    page.locator(f'[data-item="{ids[23]}"]').wait_for()
    _answer(page, ids[20:])  # a card that was added later works like the others
    assert not more.is_visible() and page.locator("#decisions-none").is_visible()


def test_a_block_goes_on_after_a_pause(visit, db_session):
    ids = _many(db_session, 15)
    page = visit()
    _answer(page, ids[:7])
    page.locator('.decisions-kinds a, a[href="/"]').first.click()
    page.wait_for_url(lambda url: not url.endswith(CARDS))
    page.wait_for_load_state("networkidle")  # the page and this test share one database session
    urgent = int(_review(db_session, "Urgent", details={**DETAILS, "absender": "Somebody new"}).id)
    page = visit("/")
    assert page.locator("main h1").inner_text() == "7 of 10 done, 3 to go."
    page.get_by_role("link", name="Finish the block").click()
    page.wait_for_url(f"**{CARDS}")
    # What arrived meanwhile waits for the next block.
    assert _on_page(page) == ids[7:10] and page.locator("#decisions-answered").inner_text() == "7 of 10 done"
    _answer(page, ids[7:10])
    page.locator("#decisions-more a").first.click()
    page.locator(f'[data-item="{urgent}"]').wait_for()
    assert _on_page(page) == [urgent, *ids[10:]]


def test_a_block_that_does_not_load_can_be_asked_for_again(visit, db_session):
    ids = _many(db_session, 11)
    page = visit()
    _answer(page, ids[:10])
    page.route("**/attention/cards", lambda route: route.fulfill(status=500, body=""))
    page.locator("#decisions-more a").first.click()
    page.locator("#decisions-more [role=alert]").wait_for()
    page.unroute("**/attention/cards")
    page.locator("#decisions-more a").first.click()
    page.locator(f'[data-item="{ids[10]}"]').wait_for()
    assert not page.locator("#decisions-more").is_visible()
