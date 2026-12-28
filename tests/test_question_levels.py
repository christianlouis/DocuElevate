"""Levels of open questions and the round of at most 20: cards, start page, API, daily mail and push."""

import datetime as dt
import json
import re
from html import unescape
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.models import AttentionItem, DocumentReviewItem, FileRecord, NotificationPlan
from app.utils import attention_digest, attention_push
from app.utils import attention_items as ai
from app.utils.question_levels import (
    LEVEL_IMPORTANT,
    LEVEL_NOW,
    LEVEL_WAIT,
    ROUND_SIZE,
    current_round,
    rank_questions,
)
from app.utils.user_notification import EVENT_NEEDS_REVIEW
from tests.next_pages import make_letter, signed_in

NOW = dt.datetime.now(dt.timezone.utc)
CARDS = "/attention/cards"


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")


def _day(days_ago: int) -> str:
    return (NOW - dt.timedelta(days=days_ago)).date().isoformat()


def _review(
    db, title="Letter", *, arrived=0, dated=None, sender="Stadtwerke", owner="anna", **details
) -> AttentionItem:
    """Ask about a letter that arrived *arrived* days ago and is *dated* that many days back."""
    name = f"{_day(dated)}_letter.pdf" if dated is not None else "letter.pdf"
    letter = make_letter(
        db,
        owner,
        title,
        ai_metadata=json.dumps({"absender": sender, "filename": name, **details}),
        protection_level="A",
        created_at=NOW - dt.timedelta(days=arrived),
    )
    db.add(DocumentReviewItem(file_id=letter, reason="x", status="pending", created_by="system"))
    db.commit()
    return ai.produce_pending_review(db, db.get(FileRecord, letter))


def _level(db, item) -> str:
    return rank_questions(db, [item], NOW)[0].level


@pytest.mark.parametrize(
    ("letter", "level"),
    [
        ({"arrived": 2, "dated": 5}, LEVEL_IMPORTANT),
        ({"arrived": 2}, LEVEL_IMPORTANT),
        ({"arrived": 2, "sender": "unknown"}, LEVEL_IMPORTANT),  # a new letter that could not be read
        ({"arrived": 25, "dated": 40}, LEVEL_IMPORTANT),
        ({"arrived": 25}, LEVEL_WAIT),
        ({"arrived": 25, "dated": 200}, LEVEL_WAIT),
        ({"arrived": 40, "dated": 45}, LEVEL_WAIT),
        ({"arrived": 0, "dated": 3000}, LEVEL_WAIT),  # an old letter scanned today
        ({"arrived": 1, "sender": "unknown", "image_description": "A cat"}, LEVEL_WAIT),
        ({"arrived": 1, "image_description": "A letter"}, LEVEL_IMPORTANT),
    ],
)
def test_the_letter_decides_how_urgent_a_check_is(db_session, letter, level):
    assert _level(db_session, _review(db_session, **letter)) == level


def test_what_cannot_wait_comes_first(db_session):
    old = {"arrived": 100}
    due, later, waiting = (_review(db_session, name, **old) for name in ("Due", "Asked for", "Old"))
    due.due_at = NOW + dt.timedelta(days=3)
    later.snooze_until = NOW - dt.timedelta(minutes=1)
    fresh = _review(db_session, "Fresh")
    for kind in (ai.KIND_MAIL, ai.KIND_MATTER):
        db_session.add(AttentionItem(kind=kind, owner_id="anna", question="?", options="[]", state="open"))
    db_session.commit()
    ranked = rank_questions(db_session, ai.visible_items(db_session, "anna", limit=None), NOW)
    assert [(one.item.kind, one.level) for one in ranked] == [
        ("review", LEVEL_NOW),
        ("mail", LEVEL_NOW),
        ("matter", LEVEL_IMPORTANT),
        ("review", LEVEL_IMPORTANT),
        ("review", LEVEL_IMPORTANT),
        ("review", LEVEL_WAIT),
    ]
    assert [one.item.id for one in ranked if one.item.kind == "review"] == [due.id, fresh.id, later.id, waiting.id]


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_a_round_has_at_most_twenty_cards(client, db_session, interface):
    for number in range(ROUND_SIZE + 5):
        _review(db_session, f"New {number}", sender=f"Sender {number}")
    old = _review(db_session, "Old", arrived=200)
    with signed_in(client, "anna", interface=interface):
        html = client.get(CARDS).text
        assert html.count("data-item=") == ROUND_SIZE and f"{ROUND_SIZE} questions left in this round" in html
        assert f'data-item="{old.id}"' not in html and "Load the next 6<" in html
        following = client.get(_next(html)).text
        shown = _shown(following)
        assert len(shown) == 6 and shown[-1] == old.id and not set(shown) & set(_shown(html))
        assert following.count("Can wait<") == 1 and 'data-more="false"' in following
        assert _shown(client.get(_next(following)).text) == []
        # A link to one question still shows it.
        assert f'data-item="{old.id}"' in client.get(f"{CARDS}?first={old.id}").text
        for wrong in ("-1", "1,", "1;2", "x"):
            assert client.get(CARDS, params={"shown": wrong}).status_code == 422


def _shown(html: str) -> list[int]:
    return [int(number) for number in re.findall(r'data-item="(\d+)"', html)]


def _next(html: str) -> str:
    """Return the address of the next round."""
    return unescape(re.search(r'href="(/attention/cards\?[^"]*shown=[^"]*)"', html).group(1))


def test_nothing_is_left_out_when_questions_come_and_go_between_two_rounds(client, db_session):
    first = _review(db_session, "Old 0", arrived=200, sender="Sender 0")
    # A thousand open questions, as in a large old archive.
    letters = [
        FileRecord(
            owner_id="anna",
            filehash=f"many-{number}",
            local_filename=f"/tmp/many-{number}.pdf",
            file_size=1,
            ai_metadata=json.dumps({"absender": f"Sender {number}", "filename": "letter.pdf"}),
            created_at=NOW - dt.timedelta(days=200),
        )
        for number in range(1, 1000)
    ]
    db_session.add_all(letters)
    db_session.flush()
    db_session.add_all(
        AttentionItem(
            kind=first.kind, owner_id="anna", file_id=letter.id, question="?", options=first.options, state="open"
        )
        for letter in letters
    )
    db_session.commit()
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
        seen = _shown(html)
        urgent = [_review(db_session, f"Urgent {number}", sender=f"New {number}") for number in range(3)]
        for number in seen[:5]:  # answered in the app meanwhile
            db_session.get(AttentionItem, number).state = "answered"
        db_session.commit()
        html = client.get(_next(html)).text
        assert _shown(html)[:3] == [item.id for item in reversed(urgent)]
        while _shown(html):
            seen += _shown(html)
            html = client.get(_next(html)).text
    everything = {number for (number,) in db_session.query(AttentionItem.id)}
    assert len(everything) == 1003 and sorted(seen) == sorted(everything)


def test_a_new_question_of_a_group_on_the_page_comes_in_the_next_round(client, db_session):
    twins = [_review(db_session, name, sender="Twin") for name in ("One", "Two")]
    others = [_review(db_session, f"Other {number}", arrived=1, sender=f"S {number}") for number in range(ROUND_SIZE)]
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
        assert html.count("data-group ") == 1 and len(_shown(html)) == ROUND_SIZE - 1
        third = _review(db_session, "Three", sender="Twin")
        following = client.get(_next(html)).text
    assert _shown(following) == [third.id, others[0].id] and "data-group " not in following
    assert not any(f'value="{item.id}"' in following for item in twins)


def test_an_old_letter_does_not_join_the_group_of_its_sender(client, db_session):
    _review(db_session, "New one"), _review(db_session, "New two")
    ancient = _review(db_session, "Ancient", arrived=300)
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    assert html.count("data-group ") == 1 and _shown(html) == [ancient.id]


def test_what_can_wait_fills_the_round_up_with_the_most_useful_first(client, db_session):
    photo = _review(db_session, "Photo", arrived=100, sender="unknown")
    single = _review(db_session, "Single", arrived=200, sender="Someone")
    twins = [_review(db_session, name, arrived=300, sender="Twin") for name in ("Twin one", "Twin two")]
    filing = _review(db_session, "Not filed", arrived=400, sender="Other")
    filing.kind = ai.KIND_DELIVERY
    fresh = _review(db_session, "Fresh", sender="New")
    db_session.commit()
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    order = [int(number) for number in re.findall(r'aria-labelledby="decision-(\d+)"', html)]
    assert order == [fresh.id, filing.id, twins[1].id, single.id, photo.id]
    assert "5 questions left in this round" in html and 'data-more="false"' in html


def test_the_page_never_says_how_many_are_open(client, db_session):
    for number in range(2 * ROUND_SIZE + 7):
        _review(db_session, f"Old {number}", arrived=200, sender=f"Sender {number}")
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    assert len(_shown(html)) == ROUND_SIZE and f"Load the next {ROUND_SIZE}<" in html
    assert not re.search(r">\s*(47|27)\b", html)


def test_the_date_of_the_letter_is_on_the_card(client, db_session):
    """It is stored in the file name only; every card used to say that there is none."""
    _review(db_session, dated=5)
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    assert "No date was found" not in html and ">Recommended<" not in html


def test_start_page_app_and_api_ask_for_one_round(client, db_session):
    for number in range(ROUND_SIZE + 5):
        _review(db_session, f"New {number}")
    old = _review(db_session, "Old", arrived=200)
    with signed_in(client, "anna"):
        start = client.get("/").text
        assert f"{ROUND_SIZE} questions left" in start and f'href="{CARDS}"' in start
        assert client.get("/api/mobile/start").json()["open_total"] == ROUND_SIZE
        assert client.get("/api/attention/summary").json()["review"] == ROUND_SIZE
        listed = client.get("/api/attention/items?order=oldest&limit=20").json()
        assert (listed["total"], len(listed["items"]), listed["can_wait"]) == (ROUND_SIZE, ROUND_SIZE, 1)
        waiting = client.get("/api/attention/items?level=wait").json()
        assert [(item["id"], item["level"]) for item in waiting["items"]] == [(old.id, LEVEL_WAIT)]
        assert client.get("/api/attention/items?level=all").json()["total"] == ROUND_SIZE + 6
        tapped = client.get(f"/api/attention/items?first={old.id}").json()
        assert tapped["items"][0]["id"] == old.id


def test_only_questions_that_can_wait_leave_the_start_page_quiet(client, db_session):
    _review(db_session, "Old", arrived=200)
    with signed_in(client, "anna"):
        start = client.get("/").text
    assert "question left" not in start and "questions left" not in start and f'href="{CARDS}"' in start


@pytest.mark.security
def test_nobody_sees_the_questions_of_others(client, db_session):
    _review(db_session, "Mine", owner="ben"), _review(db_session, "Mine too", owner="ben", arrived=200)
    assert current_round(db_session, "anna") == []
    with signed_in(client, "anna"):
        for level in ("round", "wait", "all"):
            listed = client.get(f"/api/attention/items?level={level}").json()
            assert (listed["total"], listed["can_wait"]) == (0, 0)
        assert "Mine" not in client.get(CARDS).text


def test_the_daily_mail_brings_one_round_and_the_rest_later(db_session):
    for number in range(ROUND_SIZE + 5):
        _review(db_session, f"New {number}").created_at = NOW - dt.timedelta(days=4)
    _review(db_session, "Old", arrived=200).created_at = NOW - dt.timedelta(days=4)
    db_session.commit()
    plan = NotificationPlan(owner_id="anna")
    first = attention_digest._collect(db_session, plan, NOW - dt.timedelta(days=1), NOW)
    assert (len(first.items), len(first.back), first.more) == (ROUND_SIZE, ROUND_SIZE, True)
    for item in first.back:
        ai.mark_resurfaced(item, NOW)
    second = attention_digest._collect(db_session, plan, NOW, NOW + dt.timedelta(days=1))
    assert len(second.back) == 5 and not {item.id for item in second.back} & {item.id for item in first.items}
    for item in second.back:
        ai.mark_resurfaced(item, NOW)
    third = attention_digest._collect(db_session, plan, NOW, NOW + dt.timedelta(days=2))
    assert not third.back and not third.new  # nothing to say, whatever can wait


@pytest.mark.parametrize(("arrived", "sent"), [(0, True), (200, False)])
def test_no_push_for_a_question_that_can_wait(db_session, monkeypatch, arrived, sent):
    item = _review(db_session, arrived=arrived)
    push, redis = MagicMock(), MagicMock()
    monkeypatch.setattr("app.utils.push_notification.send_push_to_owner", push)
    monkeypatch.setattr(attention_push, "_redis", lambda: redis)
    session = MagicMock()
    session.return_value.__enter__.return_value = db_session
    monkeypatch.setattr(attention_push, "SessionLocal", session)
    assert attention_push.notify_attention("anna", EVENT_NEEDS_REVIEW, int(item.file_id)) is sent
    assert push.called is sent and redis.set.called is sent
