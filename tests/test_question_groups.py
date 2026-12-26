"""Many similar questions answered at once (#1931): grouping, partial failure, the way back, and the card."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import AttentionItem, DocumentReviewItem, DocumentSplitProposal, FileRecord
from app.utils import attention_items as ai
from app.utils import question_groups as groups
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

CARDS = "/attention/cards"
ANSWER = "/api/attention/item-groups/answer"
UNDO = "/api/attention/item-groups/undo"


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")


def _review(db, title, owner="anna", sender: str | None = "Stadtwerke", date="2026-11-03", **fields) -> int:
    details = {"absender": sender, "date": date, "document_type": "Invoice"}
    letter = make_letter(db, owner, title, ai_metadata=json.dumps(details), protection_level="A", **fields)
    db.add(DocumentReviewItem(file_id=letter, reason="x", status="pending", created_by="system"))
    db.commit()
    return int(ai.produce_pending_review(db, db.get(FileRecord, letter)).id)


def _scan(db, title, sender="Stadtwerke") -> int:
    letter = make_letter(db, "anna", title, ai_metadata=json.dumps({"absender": sender}), protection_level="A")
    parts = [{"start_page": 0, "end_page": 1}, {"start_page": 2, "end_page": 4}]
    row = {"status": "needs_review", "detector_version": 1, "page_count": 5, "part_count": 2}
    db.add(DocumentSplitProposal(file_id=letter, parts=json.dumps({"parts": parts}), **row))
    item = ai.produce_split(db, letter)
    db.commit()
    return int(item.id)


def _states(db, ids) -> list[str]:
    db.expire_all()
    return [db.get(AttentionItem, i).state for i in ids]


def _reviews(db) -> list[str]:
    return [row.status for row in db.query(DocumentReviewItem).order_by(DocumentReviewItem.id)]


def _grouped(db, **options) -> list[list[int]]:
    items = ai.visible_items(db, "anna", limit=None)
    return [[int(i.id) for i in group] for group in groups.group_items(items, groups.senders(db, items), **options)]


# -- grouping ------------------------------------------------------------------


def test_only_the_same_sender_and_kind_belong_together(db_session):
    a, b = _review(db_session, "a"), _review(db_session, "b", sender="  STADTWERKE ")
    other = _review(db_session, "c", sender="Versicherung")
    nobody = [_review(db_session, "d", sender=None), _review(db_session, "e", sender=None)]
    delivery = []
    for title in ("f", "g"):
        letter = make_letter(db_session, "anna", title, ai_metadata='{"absender": "Stadtwerke"}')
        delivery.append(int(ai.produce_delivery(db_session, letter, "upload_to_dropbox").id))
    db_session.commit()
    found = _grouped(db_session)
    assert [b, a] in found
    assert all([single] in found for single in (other, *nobody, *delivery))


def test_owners_are_never_mixed(db_session, monkeypatch):
    _review(db_session, "a"), _review(db_session, "b", owner="ben")
    monkeypatch.setattr(settings, "multi_user_enabled", False)  # one person sees both
    assert [len(group) for group in _grouped(db_session)] == [1, 1]


def test_a_group_is_limited_and_one_question_can_stay_alone(db_session, monkeypatch):
    ids = [_review(db_session, str(n)) for n in range(5)]
    monkeypatch.setattr(groups, "MAX_GROUP", 2)
    assert [len(group) for group in _grouped(db_session)] == [2, 2, 1]
    assert [ids[2]] in _grouped(db_session, alone=ids[2])


# -- answering and taking back -------------------------------------------------


def test_a_group_of_three_is_closed_and_opened_again(client, db_session):
    ids = [_review(db_session, title) for title in "abc"]
    with signed_in(client, "anna"):
        answer = client.post(ANSWER, json={"item_ids": ids, "answer_key": "ok"})
        assert answer.status_code == 200
        assert answer.json() == {"done": ids, "settled": [], "failed": [], "confirmation": "Questions answered: 3"}
        assert _states(db_session, ids) == ["answered"] * 3 and _reviews(db_session) == ["resolved"] * 3
        back = client.post(UNDO, json={"item_ids": ids}).json()
    assert back["done"] == ids and back["confirmation"] == "Questions open again: 3"
    assert _states(db_session, ids) == ["open"] * 3 and _reviews(db_session) == ["pending"] * 3


def test_a_group_can_be_put_off_and_fetched_back(client, db_session):
    ids = [_review(db_session, title) for title in "ab"]
    with signed_in(client, "anna"):
        client.post(ANSWER, json={"item_ids": ids, "answer_key": "later_7d"})
        assert ai.visible_items(db_session, "anna") == []
        assert client.post(UNDO, json={"item_ids": ids}).json()["done"] == ids
    db_session.expire_all()
    assert len(ai.visible_items(db_session, "anna")) == 2


def test_a_partly_failed_group_names_what_stays_open(client, db_session, monkeypatch):
    good, bad, settled = (_review(db_session, title) for title in ("Good", "Bad", "Settled"))
    ai.answer_question(db_session, settled, "ok", "anna", "web")
    real = ai._ACTIONS[ai.KIND_REVIEW]

    def action(db, item, *rest):
        if item.id == bad:
            item.answer_text = "half done"
            raise RuntimeError("database went away")
        return real(db, item, *rest)

    monkeypatch.setitem(ai._ACTIONS, ai.KIND_REVIEW, action)
    with signed_in(client, "anna"):
        result = client.post(ANSWER, json={"item_ids": [bad, settled, good], "answer_key": "ok"}).json()
    assert (result["done"], result["settled"]) == ([good], [settled])
    assert result["failed"] == [{"id": bad, "title": "Bad"}]
    assert _states(db_session, [good, bad]) == ["answered", "open"]
    assert db_session.get(AttentionItem, bad).answer_text is None


def test_answers_that_cannot_be_taken_back_are_refused(client, db_session):
    letter = make_letter(db_session, "anna", "Letter")
    item = int(ai.produce_delivery(db_session, letter, "upload_to_dropbox").id)
    db_session.commit()
    review = _review(db_session, "a")
    with signed_in(client, "anna"):
        result = client.post(ANSWER, json={"item_ids": [item], "answer_key": "retry"}).json()
        assert result["failed"] == [{"id": item, "title": "Letter"}] and result["done"] == []
        assert client.post(ANSWER, json={"item_ids": [review], "answer_key": "open_web"}).status_code == 422
        assert client.post(ANSWER, json={"item_ids": [], "answer_key": "ok"}).status_code == 422
        too_many = list(range(1, groups.MAX_GROUP + 2))
        assert client.post(ANSWER, json={"item_ids": too_many, "answer_key": "ok"}).status_code == 422
    assert _states(db_session, [item, review]) == ["open", "open"]


@pytest.mark.security
def test_nobody_else_sees_answers_or_reopens_the_group(client, db_session):
    """Neither a member of the same Tribe nor the admin of another one, and they learn nothing about it."""
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "montag", {"mia": "Mia"}, admin="mia")
    ids = [_review(db_session, f"SECRET-{n}", tribe_id="sonntag") for n in range(2)]
    hidden = [{"id": i, "title": ""} for i in ids]
    for other in ("ben", "mia"):
        with signed_in(client, other):
            assert "SECRET" not in client.get(CARDS).text
            assert client.post(ANSWER, json={"item_ids": ids, "answer_key": "ok"}).json()["failed"] == hidden
    assert _states(db_session, ids) == ["open"] * 2
    for i in ids:
        ai.answer_question(db_session, i, "ok", "anna", "web")
    for other in ("ben", "mia"):
        with signed_in(client, other):
            assert client.post(UNDO, json={"item_ids": ids}).json()["failed"] == hidden
    assert _states(db_session, ids) == ["answered"] * 2


# -- the card ------------------------------------------------------------------


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_the_page_shows_one_card_for_the_group(client, db_session, interface):
    _review(db_session, "<b>First</b>", sender="Stadt & Werke")
    second = _review(db_session, "Second", sender="Stadt & Werke", date=None)
    _review(db_session, "Alone", sender="Versicherung")
    with signed_in(client, "anna", interface=interface):
        html = client.get(CARDS).text
        assert html.count("data-group ") == 1 and html.count("data-item=") == 1 and "3 open questions" in html
        assert "Is the information for these 2 documents from Stadt &amp; Werke right?" in html
        assert "&lt;b&gt;First&lt;/b&gt;" in html and "<b>First</b>" not in html
        assert html.index("data-item=") < html.index(
            "data-group "
        )  # the newest letter comes first, not the largest group
        # The one without a date is not ticked, and the card says why.
        assert "ticked: 1 of 2" in html and "No date was found" in html
        alone = client.get(f"{CARDS}?first={second}").text
    assert f'data-item="{second}"' in alone and "data-group " not in alone


def test_what_is_due_and_matters_come_before_the_letters():
    from app.views.decisions import _by_urgency

    now = datetime.now(timezone.utc)
    soon, later = (AttentionItem(id=i, due_at=now + timedelta(days=i)) for i in (1, 6))
    pair, single, tapped = [AttentionItem(id=2), AttentionItem(id=3)], [AttentionItem(id=4)], [AttentionItem(id=5)]
    matter = AttentionItem(id=7, kind=ai.KIND_MATTER)
    cards = _by_urgency([single, pair, [matter], [later], [soon], tapped], 5)
    assert cards == [tapped, [soon], [later], [matter], single, pair]


def test_the_newest_letter_comes_first_however_often_a_question_came_back(client, db_session):
    now = datetime.now(timezone.utc)
    newest, oldest, middle = (_review(db_session, f"Letter {i}", sender=f"Sender {i}") for i in range(3))
    for item_id, days in ((newest, 0), (oldest, 30), (middle, 7)):
        item = db_session.get(AttentionItem, item_id)
        db_session.get(FileRecord, item.file_id).created_at = now - timedelta(days=days)
        item.resurface_count = int(item_id == oldest)
    db_session.commit()
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    assert sorted((newest, middle, oldest), key=lambda i: html.index(f'data-item="{i}"')) == [newest, middle, oldest]


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


@pytest.fixture
def page(client, browser):
    with signed_in(client, "anna"), live_app(client) as address:
        context = browser.new_context(base_url=address)
        page = context.new_page()
        problems = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        yield page
        assert problems == []
        context.close()


def test_undo_goes_away_when_the_scans_are_split(page, db_session, monkeypatch):
    ids = [_scan(db_session, title) for title in ("First", "Second")]
    monkeypatch.setattr("app.utils.split_start.undo_seconds", lambda: 1)
    page.goto(CARDS)
    card = page.locator("[data-group]")
    with patch("app.tasks.split_on_ingest.split_incoming_document.apply_async") as queue:
        card.locator('[data-answer="correct"]').click()
        card.get_by_text("Scans split in a minute: 2").wait_for()
    assert queue.call_count == 2 and _states(db_session, ids) == ["answered"] * 2
    card.locator("[data-undo]").wait_for(state="hidden")


def test_the_group_is_answered_with_one_click_and_reopened(page, db_session):
    ids = [_review(db_session, title) for title in ("First", "Second", "Third")]
    page.goto(CARDS)
    card = page.locator("[data-group]")
    card.locator("summary").click()
    card.locator(f'input[value="{ids[0]}"]').uncheck()
    assert card.locator("summary").inner_text().endswith("ticked: 2 of 3")
    card.locator('[data-answer="ok"]').click()
    card.get_by_text("Questions answered: 2").wait_for()
    assert card.get_by_text("Not ticked, still open: 1").is_visible()
    assert page.locator("#decisions-left").inner_text() == "1 open question"
    assert page.locator("#decisions-more a").is_visible()
    assert _states(db_session, ids) == ["open", "answered", "answered"]
    card.locator("[data-undo]").click()
    card.locator(".decision-open").wait_for()
    assert page.locator("#decisions-left").inner_text() == "3 open questions"
    assert _states(db_session, ids) == ["open"] * 3


def test_without_a_tick_there_is_nothing_to_answer(page, db_session):
    _review(db_session, "First"), _review(db_session, "Second")
    page.goto(CARDS)
    card = page.locator("[data-group]")
    card.locator("summary").click()
    card.locator("[data-all]").uncheck()
    assert card.locator('[data-answer="ok"]').is_disabled()
    card.locator("[data-all]").check()
    assert card.locator("li input:checked").count() == 2 and card.locator('[data-answer="ok"]').is_enabled()


def test_the_card_names_what_did_not_work(page, db_session, monkeypatch):
    good, bad = _review(db_session, "Good"), _review(db_session, "<i>Bad</i>")
    real = ai._ACTIONS[ai.KIND_REVIEW]

    def action(db, item, *rest):
        if item.id == bad:
            raise ai.NotFound(item.id)
        return real(db, item, *rest)

    monkeypatch.setitem(ai._ACTIONS, ai.KIND_REVIEW, action)
    page.goto(CARDS)
    page.locator('[data-group] [data-answer="ok"]').click()
    page.locator(".decision-rest li").wait_for()
    assert page.locator(".decision-rest li").all_inner_texts() == ["<i>Bad</i>"]
    assert page.locator("#decisions-left").inner_text() == "1 open question"
    assert _states(db_session, [good, bad]) == ["answered", "open"]


def test_a_request_that_fails_opens_the_card_again(page, db_session):
    _review(db_session, "First"), _review(db_session, "Second")
    page.goto(CARDS)
    page.route("**/item-groups/answer", lambda route: route.fulfill(status=500, body="{}"))
    page.locator('[data-group] [data-answer="ok"]').click()
    page.get_by_text("Your answer was not saved.").wait_for()
    assert page.locator(".decision-open").is_visible()
    assert page.locator("#decisions-left").inner_text() == "2 open questions"


@pytest.mark.parametrize("interface", ["next", "classic"])
@pytest.mark.parametrize("width", [320, 1280])
def test_the_card_fits_and_can_be_tapped(client, browser, db_session, interface, width):
    long = "Donaudampfschifffahrtsgesellschaftskapitänsversicherungsbestätigung"
    _review(db_session, long, date=None), _review(db_session, "Second")
    with signed_in(client, "anna", "de", interface), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}).new_page()
        page.goto(address + CARDS)
        assert page.locator(".decision-group li").first.is_visible()  # open, because one is not ticked
        too_wide = page.locator(".decisions *").evaluate_all(
            "all => all.filter(e => e.getBoundingClientRect().right > innerWidth).map(e => e.className)"
        )
        assert too_wide == []
        heights = page.locator(".decisions :is(a:not([tabindex]), button, summary, label)").evaluate_all(
            "all => all.filter(e => e.offsetParent).map(e => e.getBoundingClientRect().height)"
        )
        assert heights and min(heights) >= 43.5
        page.context.close()
