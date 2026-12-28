"""The daily round over open questions: mail (#1587), questions that come back (#1635) and quiet hours."""

import datetime as dt
import json
import re
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AttentionAnswerLink,
    AttentionItem,
    AuditLog,
    DocumentFact,
    FileRecord,
    NotificationPlan,
    TribeInvitation,
    UserNotificationTarget,
    UserProfile,
    UserSession,
)
from app.utils import answer_links, attention_digest, attention_push, fact_reminders
from app.utils.attention_digest import run_rounds
from app.utils.attention_items import (
    LATER_DAYS,
    answer_question,
    item_to_dict,
    produce_assign,
    produce_delivery,
    produce_fact_due,
    produce_review,
    produce_split,
    visible_items,
)
from app.utils.notification_plan import (
    is_quiet,
    language_of,
    mail_address,
    may_push,
    remember_language,
    round_hour,
    stop_token,
    stored_plan,
)
from app.utils.push_notification import send_push_to_owner
from tests.test_attention_items import _fact, _file, _inbox, _review, _split, db  # noqa: F401 - db is a fixture

UTC = dt.timezone.utc
#: Today at 07:15 in Berlin, whatever the season: "today" is real, because facts and questions carry real dates.
NOW = fact_reminders.instance_now().replace(hour=7, minute=15, second=0, microsecond=0).astimezone(UTC)
DAY = dt.timedelta(days=1)


@pytest.fixture(autouse=True)
def out(monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    """Catch mails and pushes."""
    monkeypatch.setattr(settings, "public_base_url", "http://localhost")
    monkeypatch.setattr(settings, "session_secret", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(settings, "email_host", "smtp.example.org")
    monkeypatch.setattr(settings, "reminder_time_zone", "Europe/Berlin")
    mocks = {"mail": MagicMock(), "push": MagicMock()}
    monkeypatch.setattr("app.utils.local_auth._smtp_send", mocks["mail"])
    monkeypatch.setattr("app.utils.push_notification.send_push_to_owner", mocks["push"])
    return mocks


def _person(db: Session, owner: str = "christian", **extra) -> None:  # noqa: F811
    db.add(UserProfile(user_id=owner, contact_email=f"{owner}@example.org", **extra))
    _signed_in(db, owner)


def _signed_in(db: Session, owner: str) -> None:  # noqa: F811
    db.add(UserSession(user_id=owner, session_token=f"s-{owner}", expires_at=NOW + DAY))
    db.commit()


def _question(db: Session, *, age: float = 0.1, owner: str = "christian", **extra) -> AttentionItem:  # noqa: F811
    record = _file(db, owner=owner, **extra)
    item = produce_review(db, record, _review(db, record))
    item.created_at = NOW - age * DAY
    db.commit()
    return item


def _mails(out: dict[str, MagicMock]) -> list[tuple[str, str, str, str]]:
    return [call.args[:4] for call in out["mail"].call_args_list]


def test_one_mail_a_day_with_working_links(client: TestClient, db: Session, out) -> None:  # noqa: F811
    _person(db)
    first = _question(db)
    second = produce_split(db, _file(db, document_title="Stapel").id)
    db.commit()
    _split(db, db.get(FileRecord, second.file_id))
    assert run_rounds(db, NOW) == {"mails": 1, "pushes": 0}
    assert run_rounds(db, NOW + dt.timedelta(hours=1)) == {"mails": 0, "pushes": 0}
    ((subject, page, plain, address),) = _mails(out)
    assert address == "christian@example.org" and subject == "2 questions for you"
    assert "Rechnung Stadtwerke" in page and "GEHEIMER" not in page + plain
    links = re.findall(r"http://localhost(/a/[\w-]+)\?o=(\w+)", plain)
    assert sorted(key for _, key in links) == ["correct", "ok", "wrong"]
    for path, key in links:
        assert client.get(f"{path}?o={key}").status_code == 200
    assert {link.owner_id for link in db.query(AttentionAnswerLink)} == {"christian"}
    path = next(path for path, key in links if key == "ok")
    proof = answer_links.csrf_proof(path.removeprefix("/a/"))
    client.post(path, data={"answer_key": "ok", "csrf_token": proof})
    db.expire_all()
    assert (first.state, second.state) == ("answered", "open")


def test_the_mail_counts_every_question_and_dates_come_first(db: Session, out, monkeypatch) -> None:  # noqa: F811
    _person(db)
    dated = _question(db)
    dated.due_at = NOW + dt.timedelta(days=2)
    db.commit()
    for _ in range(3):
        _question(db)
    monkeypatch.setattr(visible_items, "__kwdefaults__", {"now": None, "limit": 2})
    run_rounds(db, NOW)
    assert "4 " in _mails(out)[0][1]
    shown = visible_items(db, "christian", now=NOW)
    assert len(shown) == 2 and shown[0].id == dated.id  # the oldest question, but it has a date


def test_nothing_open_or_nothing_new_sends_nothing(db: Session, out) -> None:  # noqa: F811
    _person(db)
    assert run_rounds(db, NOW) == {"mails": 0, "pushes": 0}
    item = _question(db, age=1)
    assert run_rounds(db, NOW)["mails"] == 1
    assert run_rounds(db, NOW + DAY)["mails"] == 0  # still open, but neither new nor back
    answer_question(db, item.id, "ok", "christian", "web")
    assert run_rounds(db, NOW + 5 * DAY) == {"mails": 0, "pushes": 0}
    assert out["mail"].call_count == 1


@pytest.mark.parametrize(
    "extra",
    [{"is_private": True}, {"protection_level": "D1"}, {"ai_metadata": json.dumps({"title": "Befund Klinikum"})}],
)
def test_sensitive_documents_are_not_named(db: Session, out, extra) -> None:  # noqa: F811
    _person(db)
    item = _question(db, document_title="Befund Klinikum", **extra)
    run_rounds(db, NOW)
    ((subject, page, plain, _),) = _mails(out)
    assert "Klinikum" not in subject + page + plain
    assert "A private document needs you" in page and f"http://localhost/attention/cards?first={item.id}" in plain
    assert db.query(AttentionAnswerLink).count() == 0


def test_questions_go_only_to_those_who_may_answer(db: Session, out) -> None:  # noqa: F811
    for owner in ("christian", "julia", "emma"):
        _person(db, owner)
    _question(db, owner="julia", document_title="Julias Brief")
    produce_assign(db, _inbox(db))
    db.commit()
    assert run_rounds(db, NOW)["mails"] == 2
    texts = {address: plain for _, _, plain, address in _mails(out)}
    assert set(texts) == {"christian@example.org", "julia@example.org"}  # nothing for emma
    assert "Julias Brief" in texts["julia@example.org"] and "Julias Brief" not in texts["christian@example.org"]


def test_plan_hour_switch_and_missing_address(db: Session, out) -> None:  # noqa: F811
    _person(db)
    _question(db)
    _question(db, owner="julia")  # no profile and no address
    plan = stored_plan(db, "christian")
    plan.digest_hour = 9
    db.commit()
    assert run_rounds(db, NOW)["mails"] == 0
    plan.digest_enabled = False
    db.commit()
    assert run_rounds(db, NOW + dt.timedelta(hours=2))["mails"] == 0
    out["mail"].assert_not_called()


def test_a_late_first_run_waits_for_the_next_day(db: Session, out) -> None:  # noqa: F811
    _person(db)
    _question(db)
    assert run_rounds(db, NOW + dt.timedelta(hours=9))["mails"] == 0
    assert run_rounds(db, NOW + DAY)["mails"] == 1


@pytest.mark.parametrize("extra", [{"is_blocked": True}, {}])
def test_blocked_accounts_and_the_trash_send_nothing(db: Session, out, extra) -> None:  # noqa: F811
    _person(db, **extra)
    item = _question(db)
    if not extra:
        db.get(FileRecord, item.file_id).deleted_at = NOW
        db.commit()
    assert run_rounds(db, NOW) == {"mails": 0, "pushes": 0}


def test_a_failed_mail_is_tried_again(db: Session, out) -> None:  # noqa: F811
    _person(db)
    item = _question(db, age=4)
    out["mail"].side_effect = RuntimeError("smtp down")
    assert run_rounds(db, NOW) == {"mails": 0, "pushes": 0}
    db.expire_all()
    assert (item.resurface_count, db.query(AttentionAnswerLink).count()) == (0, 0)
    out["mail"].side_effect = None
    assert run_rounds(db, NOW + dt.timedelta(hours=1)) == {"mails": 1, "pushes": 1}


def test_due_dates_move_into_the_mail(db: Session, out, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    old_mail = MagicMock()
    monkeypatch.setattr(fact_reminders, "_send_email_notification", old_mail)
    monkeypatch.setattr(fact_reminders, "create_in_app_notification", MagicMock())
    _person(db)
    db.add(UserNotificationTarget(owner_id="christian", channel_type="email", name="M", config="{}", is_active=True))
    asked, other = _file(db), _file(db)
    question = produce_fact_due(db, _fact(db, asked, 1), asked)
    question.created_at = NOW - DAY
    db.commit()
    overdue = _fact(db, other, -1)
    overdue.label = "Mahnung"
    hidden = _fact(db, _file(db, is_private=True), 0)
    hidden.label = "Klinik"
    db.commit()
    fact_reminders.send_due_reminders(db, NOW)
    assert run_rounds(db, NOW)["mails"] == 1
    old_mail.assert_not_called()
    ((_, _, plain, _),) = _mails(out)
    assert plain.count("Zahlung") == 1  # once as a question, not again as a date
    assert "Mahnung" in plain and "Klinik" not in plain
    # Without the daily mail the reminder mail is back.
    stored_plan(db, "christian").digest_enabled = False
    db.query(DocumentFact).update({"reminded_1d": None, "reminded_due": None, "reminded_overdue": None})
    db.commit()
    fact_reminders.send_due_reminders(db, NOW)
    old_mail.assert_called_once()


# ---------------------------------------------------------------------------
# Questions that come back (#1635)
# ---------------------------------------------------------------------------


def test_unanswered_questions_come_back_on_schedule(db: Session, out) -> None:  # noqa: F811
    _person(db)
    old, new = _question(db, age=0.5, document_title="Alter Brief"), None
    old.snooze_until = NOW  # somebody asked for it again, so it does not turn into one that can wait
    db.commit()
    counts = []
    for day in range(0, 40):
        if day == 3:
            new = _question(db, age=-2.9, document_title="Neuer Brief")
        out["push"].reset_mock()
        out["mail"].reset_mock()
        run_rounds(db, NOW + day * DAY)
        counts.append((out["mail"].call_count, out["push"].call_count))
        if day == 3:
            plain = _mails(out)[0][2]
            assert plain.index("Alter Brief") < plain.index("Neuer Brief")
            assert plain.count("Still open since") == 1
            push = out["push"].call_args.kwargs
            assert push["body"] == "2 questions are waiting for you." and "Brief" not in json.dumps(push)
            answer_question(db, new.id, "ok", "christian", "web")
    assert [day for day, count in enumerate(counts) if count[1]] == [3, 10, 24, 38]
    assert [day for day, count in enumerate(counts) if count[0]] == [0, 3, 10, 24, 38]
    assert max(count[1] for count in counts) == 1
    assert (old.state, old.resurface_count) == ("open", 4)


def test_remind_me_later_hides_and_keeps_open(db: Session, out) -> None:  # noqa: F811
    _person(db)
    item = _question(db)
    answer_question(db, item.id, "later_3d", "christian", "app")
    assert item.state == "open" and visible_items(db, "christian") == []
    real_now = dt.datetime.now(UTC)
    assert dt.timedelta(days=2, hours=23) < _aware(item.snooze_until) - real_now <= 3 * DAY
    assert run_rounds(db, NOW + 2 * DAY) == {"mails": 0, "pushes": 0}
    assert run_rounds(db, NOW + 4 * DAY) == {"mails": 1, "pushes": 1}
    assert "Still open since" in _mails(out)[0][2]
    assert item_to_dict(item)["still_open_since"] is not None


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def test_coming_back_and_postponing_never_touch_the_source(db: Session, out) -> None:  # noqa: F811
    _person(db)
    review = _question(db)
    split_file, fact_file, inbox = _file(db), _file(db), _inbox(db)
    proposal, fact = _split(db, split_file), _fact(db, fact_file, 7)
    items = [
        review,
        produce_split(db, split_file.id),
        produce_fact_due(db, fact, fact_file),
        produce_assign(db, inbox),
        produce_delivery(db, _file(db).id, "upload_to_dropbox"),
    ]
    db.commit()
    with patch("app.api.files._queue_upload_retry") as retry, patch("app.api.tribe_inbox.hand_over") as hand_over:
        run_rounds(db, NOW + 4 * DAY)
        assert [i.resurface_count for i in items] == [1] * 5
        for item in items:
            for key in LATER_DAYS:
                answer_question(db, item.id, key, "christian", "web")
        retry.assert_not_called()
        hand_over.assert_not_called()
    db.expire_all()
    assert (proposal.review, fact.status, inbox.assignment_pending, inbox.owner_id) == (None, "open", True, "christian")
    assert [i.state for i in items] == ["open"] * 5


# ---------------------------------------------------------------------------
# Plan: quiet hours, push, address, language
# ---------------------------------------------------------------------------


def test_quiet_hours_over_midnight_move_the_round() -> None:
    plan = NotificationPlan(digest_hour=7, quiet_from=22, quiet_to=8)
    assert [is_quiet(plan, hour) for hour in (21, 22, 3, 7, 8)] == [False, True, True, True, False]
    assert round_hour(plan) == 8
    plan.quiet_to = 6
    assert round_hour(plan) == 7
    assert not is_quiet(NotificationPlan(quiet_from=8, quiet_to=8), 8)


def test_push_waits_for_the_end_of_the_quiet_hours(db: Session, out, monkeypatch) -> None:  # noqa: F811
    _signed_in(db, "christian")
    monkeypatch.setattr(attention_push, "SessionLocal", lambda: MagicMock(__enter__=lambda _: db, __exit__=MagicMock()))
    claim = MagicMock(return_value=True)
    monkeypatch.setattr(attention_push, "_claim_window", claim)
    plan = stored_plan(db, "christian")
    plan.quiet_from, plan.quiet_to = 22, 6
    db.commit()
    night = NOW - dt.timedelta(hours=4)
    assert may_push(db, "christian", NOW) and not may_push(db, "christian", night)
    with patch("app.utils.attention_push.may_push", return_value=False):
        assert attention_push.notify_attention("christian", "document.needs_review", 1) is False
    claim.assert_not_called()
    _question(db, age=4 / 24)  # asked at 03:15
    assert run_rounds(db, NOW)["pushes"] == 1


def test_push_switched_off_sends_none(db: Session, monkeypatch) -> None:  # noqa: F811
    plan = stored_plan(db, "christian")
    plan.push_enabled = False
    db.commit()
    session = MagicMock(wraps=db)
    session.close = MagicMock()
    with (
        patch("app.utils.push_notification.SessionLocal", return_value=session),
        patch("app.utils.push_notification.send_expo_push_notification") as send,
    ):
        send_push_to_owner("christian", "t", "b")
    send.assert_not_called()
    _question(db, age=4)
    assert run_rounds(db, NOW)["pushes"] == 0


def test_address_and_language_fall_back(db: Session, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "default_document_language", "fr")
    assert mail_address(db, "julia") is None and mail_address(db, "julia@example.org") == "julia@example.org"
    assert language_of(db, "julia") == "fr"
    remember_language(db, "christian", "de")
    assert language_of(db, "christian") == "de" and language_of(db, "julia") == "de"  # an admin of julia's Tribe
    remember_language(db, "julia", "en")
    assert language_of(db, "julia") == "en"
    _person(db, "julia", preferred_language="it")
    assert language_of(db, "julia") == "it"
    remember_language(db, "julia", "xx")
    assert db.query(NotificationPlan).filter_by(owner_id="julia").one().seen_language == "en"


def test_mail_can_be_stopped_without_signing_in(client: TestClient, db: Session, out) -> None:  # noqa: F811
    _person(db)
    _question(db)
    run_rounds(db, NOW)
    path = re.search(r"http://localhost(/a/\S+/mail)", _mails(out)[0][2]).group(1)
    token = path.split("/")[2]
    page = client.get(path)
    assert page.status_code == 200 and "Stop the daily mail?" in page.text and "session" not in page.cookies
    assert client.post(path, data={"csrf_token": "wrong"}).status_code == 403
    db.expire_all()
    plan = db.query(NotificationPlan).one()
    assert plan.digest_enabled is True
    assert "is off" in client.post(path, data={"csrf_token": answer_links.csrf_proof(token)}).text
    db.expire_all()
    assert plan.digest_enabled is False
    assert db.query(AuditLog).filter(AuditLog.action == "daily_mail_stopped").count() == 1
    other = stored_plan(db, "julia")
    foreign = stop_token(other).split("-")[0] + "-" + token.split("-")[1]
    for bad in (foreign, "1", "x-y", "٣-y", "99999999999-a"):
        assert client.get(f"/a/{bad}/mail").status_code == 404


def test_plan_api_stores_only_the_own_plan(client: TestClient, db: Session, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr("app.api.notifications.get_current_owner_id", lambda request: "julia")
    url = "/api/user-notifications/plan"
    assert client.get(url).json() == {
        "digest_enabled": True,
        "digest_hour": 7,
        "quiet_from": None,
        "quiet_to": None,
        "push_enabled": True,
    }
    assert db.query(NotificationPlan).count() == 0  # reading creates nothing
    body = {"digest_enabled": False, "digest_hour": 18, "quiet_from": 22, "quiet_to": 7, "push_enabled": False}
    assert client.put(url, json=body).json() == body == client.get(url).json()
    assert client.put(url, json={**body, "quiet_to": None}).status_code == 422
    assert client.put(url, json={**body, "digest_hour": 24}).status_code == 422
    assert [plan.owner_id for plan in db.query(NotificationPlan)] == ["julia"]
    monkeypatch.setattr("app.api.notifications.get_current_owner_id", lambda request: None)
    assert client.get(url).status_code == 401


def test_account_page_shows_the_plan(client: TestClient, db: Session, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr("app.utils.user_scope.get_current_owner_id", lambda request: "christian")
    monkeypatch.setattr("app.database.SessionLocal", lambda: MagicMock(__enter__=lambda _: db, __exit__=MagicMock()))
    _person(db)
    page = client.get("/account/notifications")
    assert page.status_code == 200
    assert "christian@example.org" in page.text and 'name="digest_hour"' in page.text


def test_only_one_round_wins(db: Session) -> None:  # noqa: F811
    plan = stored_plan(db, "christian")
    assert attention_digest._claim(db, plan, NOW) is True
    assert attention_digest._claim(db, plan, NOW) is False
    assert attention_digest._claim(db, plan, NOW + DAY) is True


@pytest.mark.parametrize("sign", ["invitation", "session", "setting"])
def test_nobody_hears_from_docuelevate_before_the_invitation(db: Session, out, monkeypatch, sign) -> None:  # noqa: F811
    """A profile that an admin made gets no mail until the person accepted, signed in or the operator allows it."""
    db.add(UserProfile(user_id="julia", contact_email="julia@example.org"))
    _question(db, owner="julia")
    invitation = TribeInvitation(
        tenant_id="default",
        tribe_id="family",
        invitee_id="julia",
        token_hash="t",
        invited_by="christian",
        expires_at=NOW + DAY,
    )
    db.add(invitation)
    db.commit()
    assert run_rounds(db, NOW) == {"mails": 0, "pushes": 0}
    assert db.query(NotificationPlan).count() == 0

    if sign == "invitation":
        invitation.accepted_by = "julia"
        db.commit()
    elif sign == "session":
        _signed_in(db, "julia")
    else:
        monkeypatch.setattr(settings, "daily_mail_before_invitation", True)
    assert run_rounds(db, NOW + DAY) == {"mails": 1, "pushes": 0}  # and it lists what waited meanwhile
    assert _mails(out)[0][3] == "julia@example.org"
