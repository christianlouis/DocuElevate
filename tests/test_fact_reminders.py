"""Reminders for dates and payments (#1525): lead times, one message per owner, no double send."""

import datetime as dt
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Branding, DocumentFact, FileRecord, UserNotificationPreference, UserNotificationTarget
from app.utils import fact_reminders
from app.utils.fact_reminders import collect, detail_text, instance_now, send_due_reminders
from app.utils.tribe_scope import ensure_document_scope

# 08:15 in Berlin on 2026-12-19 (UTC+1 in winter).
NOW = dt.datetime(2026, 12, 19, 7, 15, tzinfo=dt.timezone.utc)
TODAY = dt.date(2026, 12, 19)
_TRANSLATIONS = Path(__file__).resolve().parent.parent / "frontend" / "translations"


def _file(db: Session, owner: str = "alice") -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{owner}-{db.query(FileRecord).count()}",
        original_filename="a.pdf",
        local_filename="a.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps({"correspondent": "Stadtwerke"}),
    )
    db.add(record)
    db.commit()
    return record


def _fact(db: Session, record: FileRecord, days: int, **extra) -> DocumentFact:
    fact = DocumentFact(
        file_id=record.id,
        owner_id=record.owner_id,
        kind="payment_due",
        due_date=TODAY + dt.timedelta(days=days),
        amount_cents=extra.pop("amount_cents", 4200),
        currency="EUR",
        label=extra.pop("label", "Strom"),
        status=extra.pop("status", "open"),
        source="ai",
        **extra,
    )
    db.add(fact)
    db.commit()
    return fact


@pytest.fixture
def channels(monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    """Replace the three delivery channels and the push switch."""
    mocks = {"in_app": MagicMock(), "mail": MagicMock(), "push": MagicMock()}
    monkeypatch.setattr(fact_reminders, "create_in_app_notification", mocks["in_app"])
    monkeypatch.setattr(fact_reminders, "_send_email_notification", mocks["mail"])
    monkeypatch.setattr("app.utils.push_notification.send_push_to_owner", mocks["push"])
    monkeypatch.setattr(settings, "reminder_time_zone", "Europe/Berlin")
    return mocks


def _mail_target(db: Session, owner: str = "alice") -> UserNotificationTarget:
    target = UserNotificationTarget(
        owner_id=owner, channel_type="email", name="Mail", config=json.dumps({"to": "a@example.org"}), is_active=True
    )
    db.add(target)
    db.commit()
    return target


def test_instance_time_zone() -> None:
    assert instance_now(NOW).hour == 8


def test_collects_each_lead_time_and_ignores_the_rest(db_session: Session) -> None:
    record = _file(db_session)
    for days in (7, 1, 0, -1, 3, -2, 30):
        _fact(db_session, record, days, label=f"d{days}")
    kinds = {item.fact.label: item.kind for item in collect(db_session, TODAY)["alice"]}
    assert kinds == {"d7": "7d", "d1": "1d", "d0": "due", "d-1": "overdue"}


def test_done_and_dismissed_facts_send_nothing(db_session: Session, channels: dict[str, MagicMock]) -> None:
    record = _file(db_session)
    _fact(db_session, record, 1, status="done")
    _fact(db_session, record, 0, status="dismissed")
    assert send_due_reminders(db_session, NOW) == {"owners": 0, "facts": 0}
    channels["in_app"].assert_not_called()


def test_one_message_per_owner_and_a_second_run_sends_nothing(
    db_session: Session, channels: dict[str, MagicMock]
) -> None:
    record = _file(db_session)
    for days in (7, 1, 0, -1):
        _fact(db_session, record, days)
    _mail_target(db_session)
    assert send_due_reminders(db_session, NOW) == {"owners": 1, "facts": 4}
    assert channels["in_app"].call_count == channels["mail"].call_count == channels["push"].call_count == 1
    assert send_due_reminders(db_session, NOW) == {"owners": 0, "facts": 0}
    assert channels["in_app"].call_count == 1
    stamped = db_session.query(DocumentFact).filter(DocumentFact.reminded_7d.isnot(None)).count()
    assert stamped == 1


def test_nothing_goes_out_before_seven_local(db_session: Session, channels: dict[str, MagicMock]) -> None:
    record = _file(db_session)
    _fact(db_session, record, 0)
    early = dt.datetime(2026, 12, 19, 5, 30, tzinfo=dt.timezone.utc)  # 06:30 in Berlin
    assert send_due_reminders(db_session, early)["facts"] == 0
    assert send_due_reminders(db_session, NOW)["facts"] == 1


def test_push_has_counts_only_while_mail_has_details(db_session: Session, channels: dict[str, MagicMock]) -> None:
    record = _file(db_session)
    _fact(db_session, record, 0, label="Stromrechnung")
    _mail_target(db_session)
    send_due_reminders(db_session, NOW)
    push = channels["push"].call_args.kwargs
    assert "Stromrechnung" not in push["title"] + push["body"] and "Stadtwerke" not in push["body"]
    mail_text = channels["mail"].call_args.args[2]
    assert "Stromrechnung" in mail_text and "Stadtwerke" in mail_text and "42.00 EUR" in mail_text
    assert "/upcoming" in mail_text


def test_push_text_uses_the_own_name_of_the_instance(db_session: Session, channels: dict[str, MagicMock]) -> None:
    db_session.add(Branding(scope="instance", product_name="Acme Archive"))
    _fact(db_session, _file(db_session), 0)
    send_due_reminders(db_session, NOW)
    body = channels["push"].call_args.kwargs["body"]
    assert "Open Acme Archive for details" in body and "DocuElevate" not in body


def test_lists_five_and_counts_the_rest(db_session: Session, channels: dict[str, MagicMock]) -> None:
    record = _file(db_session)
    for index in range(8):
        _fact(db_session, record, 0, label=f"item{index}", amount_cents=index + 1)
    send_due_reminders(db_session, NOW)
    message = channels["in_app"].call_args.kwargs["message"]
    assert sum(1 for line in message.splitlines() if line.startswith("- ")) == 5
    assert "3 more" in message
    assert channels["in_app"].call_count == 1


def test_low_confidence_skips_the_seven_day_reminder_and_is_flagged_later(db_session: Session) -> None:
    record = _file(db_session)
    _fact(db_session, record, 7, confidence=40, label="early")
    _fact(db_session, record, 0, confidence=40, label="today")
    items = collect(db_session, TODAY)["alice"]
    assert [item.fact.label for item in items] == ["today"]
    assert "please check" in detail_text(items, "en")


def test_lead_times_can_be_switched_off(db_session: Session, channels: dict[str, MagicMock]) -> None:
    record = _file(db_session)
    _fact(db_session, record, 7)
    _fact(db_session, record, 1)
    _fact(db_session, record, 0)
    for channel in ("lead_7d", "lead_1d"):
        db_session.add(
            UserNotificationPreference(
                owner_id="alice", event_type="fact.due", channel_type=channel, target_id=None, is_enabled=False
            )
        )
    db_session.commit()
    assert [item.kind for item in collect(db_session, TODAY)["alice"]] == ["due"]


def test_channels_can_be_switched_off(db_session: Session, channels: dict[str, MagicMock]) -> None:
    record = _file(db_session)
    _fact(db_session, record, 0)
    target = _mail_target(db_session)
    db_session.add_all(
        [
            UserNotificationPreference(
                owner_id="alice", event_type="fact.due", channel_type="email", target_id=target.id, is_enabled=False
            ),
            UserNotificationPreference(
                owner_id="alice", event_type="fact.due", channel_type="push", target_id=None, is_enabled=False
            ),
        ]
    )
    db_session.commit()
    send_due_reminders(db_session, NOW)
    channels["mail"].assert_not_called()
    channels["push"].assert_not_called()
    channels["in_app"].assert_called_once()


def test_reminders_never_cross_owners(db_session: Session, channels: dict[str, MagicMock]) -> None:
    mine, theirs = _file(db_session), _file(db_session, owner="bob")
    _fact(db_session, mine, 0, label="mine")
    _fact(db_session, theirs, 0, label="theirs")
    send_due_reminders(db_session, NOW)
    by_owner = {call.kwargs["owner_id"]: call.kwargs["message"] for call in channels["in_app"].call_args_list}
    assert "mine" in by_owner["alice"] and "theirs" not in by_owner["alice"]
    assert "theirs" in by_owner["bob"] and "mine" not in by_owner["bob"]


def test_a_failing_owner_does_not_stop_the_others(db_session: Session, channels: dict[str, MagicMock]) -> None:
    _fact(db_session, _file(db_session), 0)
    _fact(db_session, _file(db_session, owner="bob"), 0)
    channels["in_app"].side_effect = [RuntimeError("boom"), None]
    result = send_due_reminders(db_session, NOW)
    assert result["owners"] == 1


def test_task_uses_the_database_and_reports_counts(db_session: Session) -> None:
    from app.tasks.fact_reminders import send_fact_reminders

    with (
        patch("app.tasks.fact_reminders.SessionLocal") as session_local,
        patch("app.tasks.fact_reminders.send_due_reminders", return_value={"owners": 2, "facts": 5}),
    ):
        session_local.return_value.__enter__.return_value = db_session
        assert send_fact_reminders() == {"owners": 2, "facts": 5}


def test_beat_schedule_and_route_exist() -> None:
    from app.celery_app import celery

    name = "app.tasks.fact_reminders.send_fact_reminders"
    worker_source = (Path(__file__).resolve().parent.parent / "app" / "celery_worker.py").read_text(encoding="utf-8")
    assert f'"task": "{name}"' in worker_source
    assert "send_fact_reminders" in worker_source.split("beat_schedule")[0]
    assert celery.conf.task_routes[name]["queue"] == "upload_maintenance"


def test_event_is_listed_in_the_preferences() -> None:
    from app.utils.user_notification import EVENT_FACT_DUE, USER_EVENT_LABELS

    assert EVENT_FACT_DUE in USER_EVENT_LABELS


def test_translations_have_the_same_reminder_keys() -> None:
    def keys(lang: str) -> set[str]:
        data = json.loads((_TRANSLATIONS / f"{lang}.json").read_text(encoding="utf-8"))
        return {key for key in data if key.startswith("reminders.")}

    assert keys("en") and keys("en") == keys("de")
