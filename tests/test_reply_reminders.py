"""One reminder when a reply has not arrived (#1938), and none when it has."""

import datetime as dt
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, Matter, SentLetter, UserProfile
from app.services import matters
from app.utils import attention_digest, fact_reminders
from app.utils.reply_reminders import missing_replies, send_reply_reminders
from tests.test_fact_reminders import _mail_target, channels  # noqa: F401
from tests.test_matters import _invoice, _letter, _matter_id, _reminder, people  # noqa: F401

pytestmark = pytest.mark.integration

TODAY = dt.date.today()
#: Noon, so that the day is the same in Berlin and in UTC.
NOW = dt.datetime.combine(TODAY, dt.time(12), tzinfo=dt.timezone.utc)
NEVER = {"owners": 0, "matters": 0}


def _waiting(db: Session, days: int = -1, **letter) -> Matter:
    """A matter with one letter whose reply was expected *days* from today."""
    record = _invoice(db, **letter)
    matter = matters.wait_for_reply(db, record, TODAY + dt.timedelta(days=days))
    db.commit()
    return matter


def test_exactly_one_reminder_when_nothing_arrived(db_session: Session, channels) -> None:  # noqa: F811
    matter = _waiting(db_session)
    _mail_target(db_session, "anna")
    assert send_reply_reminders(db_session, NOW) == {"owners": 1, "matters": 1}
    assert send_reply_reminders(db_session, NOW) == NEVER
    assert send_reply_reminders(db_session, NOW + dt.timedelta(days=1)) == NEVER
    for name in ("in_app", "mail", "push"):
        channels[name].assert_called_once()
    told = channels["in_app"].call_args.kwargs
    assert told["owner_id"] == "anna" and matter.title in told["message"] and f"/matters/{matter.id}" in told["message"]
    push = channels["push"].call_args.kwargs
    assert matter.title not in push["title"] + push["body"]
    db_session.refresh(matter)
    assert (matter.state, matter.waiting_until) == ("open", TODAY - dt.timedelta(days=1))

    # A new date allows a new reminder.
    matters.set_state(matter, "waiting", source="user")
    matter.waiting_until = TODAY + dt.timedelta(days=2)
    db_session.commit()
    assert send_reply_reminders(db_session, NOW + dt.timedelta(days=2)) == NEVER
    assert send_reply_reminders(db_session, NOW + dt.timedelta(days=3))["matters"] == 1


def test_no_reminder_when_a_letter_arrived_in_time(db_session: Session, channels) -> None:  # noqa: F811
    matter = _waiting(db_session, days=3)
    _reminder(db_session)
    db_session.refresh(matter)
    assert (matter.state, matter.waiting_until) == ("open", None)
    assert send_reply_reminders(db_session, NOW + dt.timedelta(days=4)) == NEVER
    channels["in_app"].assert_not_called()


def test_a_late_reply_clears_the_note(db_session: Session, channels) -> None:  # noqa: F811
    matter = _waiting(db_session)
    send_reply_reminders(db_session, NOW)
    _reminder(db_session)
    db_session.refresh(matter)
    assert matter.waiting_until is None


def test_not_on_the_day_itself_and_not_at_night(db_session: Session, channels) -> None:  # noqa: F811
    _waiting(db_session, days=0)
    assert send_reply_reminders(db_session, NOW) == NEVER
    tomorrow = NOW + dt.timedelta(days=1)
    assert send_reply_reminders(db_session, tomorrow.replace(hour=1)) == NEVER
    assert send_reply_reminders(db_session, tomorrow)["matters"] == 1


def test_only_the_owner_is_told(db_session: Session, channels, people) -> None:  # noqa: F811
    _waiting(db_session)  # everybody in the Tribe may see this letter
    send_reply_reminders(db_session, NOW)
    assert [call.kwargs["owner_id"] for call in channels["in_app"].call_args_list] == ["anna"]
    assert [call.kwargs["owner_id"] for call in channels["push"].call_args_list] == ["anna"]


def test_a_failed_reminder_is_tried_again(db_session: Session, channels) -> None:  # noqa: F811
    _waiting(db_session)
    channels["in_app"].side_effect = [RuntimeError("down"), None]
    assert send_reply_reminders(db_session, NOW) == NEVER
    assert send_reply_reminders(db_session, NOW)["matters"] == 1


def test_a_sensitive_matter_is_not_named_and_a_deleted_one_is_silent(db_session: Session, channels) -> None:  # noqa: F811
    matter = _waiting(db_session, protection_level="D1")
    record = db_session.query(FileRecord).one()
    assert attention_digest.is_sensitive(record)
    record.deleted_at = NOW
    db_session.commit()
    assert send_reply_reminders(db_session, NOW) == NEVER
    record.deleted_at = None
    db_session.commit()
    send_reply_reminders(db_session, NOW)
    text = channels["in_app"].call_args.kwargs["message"]
    assert matter.title not in text and "a private matter" in text


def test_the_daily_mail_lists_it_instead_of_a_second_mail(db_session: Session, channels, monkeypatch) -> None:  # noqa: F811
    matter = _waiting(db_session)
    _mail_target(db_session, "anna")
    db_session.add(UserProfile(user_id="anna", preferred_language="de"))
    db_session.commit()
    monkeypatch.setattr(fact_reminders, "digest_address", lambda *args: "a@example.org")
    send_reply_reminders(db_session, NOW)
    channels["mail"].assert_not_called()
    # The round of the day may come later than the reminder.
    replies = missing_replies(db_session, TODAY, again=True)
    assert "anna" in attention_digest._people(db_session, TODAY)
    monkeypatch.setattr(attention_digest, "digest_address", lambda *args: "a@example.org")
    monkeypatch.setattr(attention_digest, "is_reachable", lambda *args: True)
    monkeypatch.setattr(attention_digest, "has_arrived", lambda *args: True)
    monkeypatch.setattr(attention_digest, "_is_time", lambda *args: True)
    with patch("app.utils.local_auth._smtp_send", MagicMock()) as smtp:
        mailed, _ = attention_digest.run_round(db_session, "anna", [], NOW, replies["anna"])
    assert mailed and "Keine Antwort bis" in smtp.call_args.args[2] and matter.title in smtp.call_args.args[2]
    assert missing_replies(db_session, TODAY + dt.timedelta(days=1), again=True) == {}


def test_a_matter_without_reply_does_not_close_the_next_day(db_session: Session, channels) -> None:  # noqa: F811
    matter = _waiting(db_session, day=TODAY - dt.timedelta(days=200))
    send_reply_reminders(db_session, NOW)
    db_session.refresh(matter)
    assert matters.close_quiet(db_session, TODAY) == 0
    assert matters.close_quiet(db_session, TODAY + dt.timedelta(days=95)) == 1


def test_waiting_for_the_reply_to_a_posted_letter(db_session: Session, client, people) -> None:  # noqa: F811
    day = TODAY - dt.timedelta(days=1)
    letter = _letter(db_session, "Az. 63-1/2025-0042", sender="Anna", day=day, metadata={"empfaenger": "Bauamt"})
    common = {"owner_id": "anna", "title": "x", "provider": "p", "options": "{}", "pages": 1, "sha256": "x"}
    db_session.add(SentLetter(**common, file_id=letter.id, reference="r", status="sent", is_test=False, created_at=NOW))
    db_session.commit()
    url = f"/api/files/{letter.id}/matter/wait"
    until = (TODAY + dt.timedelta(days=14)).isoformat()
    assert client.post(url, json={"until": (TODAY - dt.timedelta(days=1)).isoformat()}).status_code == 422
    people["me"] = "ben"
    assert client.post(url, json={"until": until}).status_code == 404
    people["me"] = "anna"
    matter = client.post(url, json={"until": until}).json()["matter"]
    assert (matter["state"], matter["waiting_until"], matter["counterparty"]) == ("waiting", until, "Bauamt")
    # The reply quotes the number: it joins and ends the waiting.
    reply = _letter(db_session, "Unser Aktenzeichen: 63-1/2025-0042", sender="Bauamt")
    assert _matter_id(db_session, reply) == matter["id"]
    assert client.get(f"/api/matters/{matter['id']}").json()["state"] == "open"


def test_the_task_sends_both_kinds(db_session: Session, monkeypatch) -> None:
    from app.tasks import fact_reminders as task

    monkeypatch.setattr(task, "SessionLocal", MagicMock)
    monkeypatch.setattr(task, "produce_due_facts", MagicMock())
    monkeypatch.setattr(task, "send_due_reminders", MagicMock(return_value={"owners": 0, "facts": 0}))
    replies = MagicMock(side_effect=RuntimeError("down"))
    monkeypatch.setattr(task, "send_reply_reminders", replies)
    assert task.send_fact_reminders() == {"owners": 0, "facts": 0}
    replies.assert_called_once()
    assert settings.reminder_time_zone
