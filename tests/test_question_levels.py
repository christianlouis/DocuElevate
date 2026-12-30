"""Levels of open questions and the round of at most 10: cards, start page, API, daily mail and push."""

import datetime as dt
import json
import re
from unittest.mock import MagicMock, patch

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


def _shown(html: str) -> list[int]:
    return [int(number) for number in re.findall(r'data-item="(\d+)"', html)]


def _settle(db, numbers: list[int]) -> None:
    for number in numbers:
        db.get(AttentionItem, number).state = "answered"
    db.commit()


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_a_block_has_ten_cards_and_stays_until_it_is_done(client, db_session, interface):
    for number in range(ROUND_SIZE + 5):
        _review(db_session, f"New {number}", sender=f"Sender {number}")
    old = _review(db_session, "Old", arrived=200)
    with signed_in(client, "anna", interface=interface):
        html = client.get(CARDS).text
        block = _shown(html)
        assert len(block) == ROUND_SIZE == 10 and "10 questions left in this round" in html
        assert "0 of 10 done" in html and old.id not in block and ">Next 6<" in html
        _settle(db_session, block[:7])
        urgent = _review(db_session, "Urgent", sender="New")
        html = client.get(CARDS).text
        assert _shown(html) == block[7:] and "7 of 10 done" in html
        # One kind only is a block of its own.
        assert urgent.id in _shown(client.get(f"{CARDS}?kind=review").text)
        assert _shown(client.get(CARDS).text) == block[7:]
        # A tapped notification takes the place of the last one, which comes back in the next block.
        html = client.get(f"{CARDS}?first={old.id}").text
        assert _shown(html) == [old.id, *block[7:9]] and "7 of 10 done" in html
        _settle(db_session, _shown(html))
        html = client.get(CARDS).text
        assert _shown(html)[0] == urgent.id and block[9] in _shown(html) and "0 of 7 done" in html


def test_a_block_ends_with_the_day_and_fills_up_when_it_is_small(client, db_session, monkeypatch):
    first = [_review(db_session, f"New {number}", sender=f"Sender {number}").id for number in range(3)]
    with signed_in(client, "anna"):
        assert _shown(client.get(CARDS).text) == first[::-1]
        _settle(db_session, first[2:])
        late = _review(db_session, "Late", sender="Late")
        html = client.get(CARDS).text
        assert _shown(html) == [first[1], first[0], late.id] and "1 of 4 done" in html
        monkeypatch.setattr("app.utils.question_block._today", lambda: "2099-01-01")
        assert "0 of 3 done" in client.get(CARDS).text


@pytest.mark.security
def test_a_block_shows_nothing_that_belongs_to_somebody_else(client, db_session):
    _review(db_session, "Of Anna"), _review(db_session, "Of Ben", owner="ben")
    with signed_in(client, "anna"):
        assert "Of Anna" in client.get(CARDS).text
        # The same browser, now with somebody else signed in.
        with patch("app.auth.get_current_user", return_value={"sub": "ben"}):
            html = client.get(CARDS).text
    assert "Of Ben" in html and "Of Anna" not in html


def test_every_question_comes_up_once_in_a_large_archive(client, db_session):
    first = _review(db_session, "Old 0", arrived=200, sender="Sender 0")
    letters = [
        FileRecord(
            owner_id="anna",
            filehash=f"many-{number}",
            local_filename=f"/tmp/many-{number}.pdf",
            file_size=1,
            ai_metadata=json.dumps({"absender": f"Sender {number}", "filename": "letter.pdf"}),
            created_at=NOW - dt.timedelta(days=200),
        )
        for number in range(1, 45)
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
    seen: list[int] = []
    with signed_in(client, "anna"):
        while block := _shown(client.get(CARDS).text):
            seen += block
            _settle(db_session, block)
    assert len(seen) == 45 and sorted(seen) == sorted(number for (number,) in db_session.query(AttentionItem.id))


def test_what_can_wait_fills_the_round_up_with_the_most_useful_first(client, db_session):
    photo = _review(db_session, "Photo", arrived=100, sender="unknown")
    single = _review(db_session, "Single", arrived=200, sender="Someone")
    filing = _review(db_session, "Not filed", arrived=400, sender="Other")
    filing.kind = ai.KIND_DELIVERY
    fresh = _review(db_session, "Fresh", sender="New")
    db_session.commit()
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    order = [int(number) for number in re.findall(r'aria-labelledby="decision-(\d+)"', html)]
    assert order == [fresh.id, filing.id, single.id, photo.id]
    assert "4 questions left in this round" in html and 'data-more="false"' in html


def test_the_page_never_says_how_many_are_open(client, db_session):
    for number in range(2 * ROUND_SIZE + 7):
        _review(db_session, f"Old {number}", arrived=200, sender=f"Sender {number}")
    with signed_in(client, "anna"):
        html = client.get(CARDS).text
    assert len(_shown(html)) == ROUND_SIZE and f">Next {ROUND_SIZE}<" in html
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
