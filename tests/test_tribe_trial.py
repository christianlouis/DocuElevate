"""Trial per Tribe (#1504): reminders on the right days, read-only afterwards, and payment lifts it at once."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.billing import _handle_stripe_event
from app.config import settings
from app.models import (
    IntegrationDirection,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSubscription,
    UserIntegration,
    UserProfile,
)
from app.utils import tribe_subscriptions as packages
from app.utils.subscription import QuotaExceeded, check_upload_allowed, seed_default_plans
from app.utils.tribe_scope import personal_tribe_id
from app.utils.tribe_trial import page_notice, run_daily

START = datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)


def day(number: int) -> datetime:
    """The clock on day *number* of the trial (day 30 is the last one)."""
    return START + timedelta(days=number)


@pytest.fixture
def trial(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    """Tribe "fam" with admin anna (German) and member ben on day 0 of its trial."""
    for name, value in (
        ("multi_user_enabled", True),
        ("tribe_billing_enabled", True),
        ("stripe_secret_key", "sk_test_x"),
        ("email_host", "smtp.example.com"),
        ("reminder_time_zone", "Europe/Berlin"),
    ):
        monkeypatch.setattr(settings, name, value)
    seed_default_plans(db_session)
    db_session.add(Tenant(id="default", name="Default"))
    db_session.flush()
    db_session.add(Tribe(id="fam", tenant_id="default", name="Muster"))
    db_session.add(UserProfile(user_id="anna", contact_email="anna@example.com", preferred_language="de"))
    db_session.add(UserProfile(user_id="ben", contact_email="ben@example.com"))
    db_session.flush()
    for user, role in (("anna", "admin"), ("ben", "member")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id="fam", user_id=user, role=role))
    db_session.add(
        TribeSubscription(
            tribe_id="fam",
            plan_id="family",
            status="trial",
            trial_ends_at=day(30),
            contact_id="anna",
            period_start=START,
        )
    )
    db_session.commit()
    return db_session


@pytest.fixture
def sent(trial: Session):
    """Collect (person, title) of in-app notes and (address, title) of mails."""
    with (
        patch("app.utils.user_notification.create_in_app_notification") as note,
        patch("app.utils.tribe_subscriptions.send_plan_mail") as mail,
    ):
        yield note, mail


def _row(db: Session) -> TribeSubscription:
    db.expire_all()
    return db.get(TribeSubscription, "fam")


def _titles(sent) -> list[str]:
    note, mail = sent
    assert [c.kwargs["title"] for c in note.call_args_list] == [c.args[1] for c in mail.call_args_list]
    assert {c.kwargs["owner_id"] for c in note.call_args_list} <= {"anna"}
    assert {c.args[0] for c in mail.call_args_list} <= {"anna@example.com"}
    return [c.args[1] for c in mail.call_args_list]


def test_reminders_on_day_23_29_30_and_read_only_on_31(trial: Session, sent):
    for number in range(1, 32):
        for _ in range(2):  # a second run on the same day sends nothing
            run_daily(trial, day(number))
        expected = (number >= 23) + (number >= 29) + (number >= 30)
        assert len(_titles(sent)) == expected, number
        assert _row(trial).status == ("ended" if number == 31 else "trial"), number
    assert _titles(sent) == [
        "Die Testphase von Muster endet in 7 Tagen",
        "Die Testphase von Muster endet morgen",
        "Die Testphase von Muster endet heute",
    ]


def test_after_a_gap_only_the_latest_reminder_goes_out(trial: Session, sent):
    run_daily(trial, day(29))
    run_daily(trial, day(29))
    assert _titles(sent) == ["Die Testphase von Muster endet morgen"]


def test_a_failing_mail_does_not_repeat_or_stop_the_note(trial: Session):
    with (
        patch("app.utils.user_notification.create_in_app_notification") as note,
        patch("app.utils.tribe_subscriptions.send_plan_mail", side_effect=RuntimeError("smtp")),
    ):
        run_daily(trial, day(23))
        run_daily(trial, day(23))
    assert note.call_count == 1


def test_after_the_end_two_warnings_and_one_offer(trial: Session, sent):
    run_daily(trial, day(31))
    for since in range(1, 130):
        run_daily(trial, day(31 + since))
    titles = _titles(sent)
    assert titles[:2] == ["Muster hat noch keinen Tarif"] * 2
    assert len(titles) == 3 and "passieren" in titles[2]
    assert _row(trial).status == "ended"


def test_payment_during_the_pause_lifts_it_at_once(trial: Session, sent):
    run_daily(trial, day(31))
    with pytest.raises(QuotaExceeded):
        check_upload_allowed(trial, "ben", "family")
    assert packages.closed_reason("anna", db=trial).startswith("Dein Tribe")
    meta = {"docuelevate_tribe_id": "fam", "plan_id": "family", "billing_cycle": "monthly"}
    session = {"subscription": "sub_1", "customer": "cus_1", "metadata": meta}
    _handle_stripe_event(trial, {"type": "checkout.session.completed", "data": {"object": session}})
    check_upload_allowed(trial, "ben", "family")
    assert packages.closed_reason("anna", db=trial) is None
    row = _row(trial)
    assert (row.status, row.ended_at, row.reminder_stage) == ("active", None, 0)
    run_daily(trial, day(40))
    assert _row(trial).status == "active"


def test_free_of_charge_never_ends(trial: Session, sent):
    packages.set_by_operator(trial, "fam", "family", True)
    trial.commit()
    for number in (23, 29, 30, 31, 200):
        run_daily(trial, day(number))
    assert _row(trial).status == "active"
    assert _titles(sent) == []
    assert page_notice(trial, "anna", day(31)) is None


@pytest.mark.parametrize("name", ["stripe_secret_key", "tribe_billing_enabled"])
def test_no_trial_ends_where_nobody_could_pay(trial: Session, sent, monkeypatch: pytest.MonkeyPatch, name: str):
    monkeypatch.setattr(settings, name, None)
    run_daily(trial, day(31))
    assert _row(trial).status == "trial"
    assert _titles(sent) == []


def test_solo_trial_ends_quietly_for_members_of_a_running_tribe(trial: Session, sent):
    solo = packages.start_solo(trial, "ben")
    solo.trial_ends_at = day(10)
    trial.commit()
    for number in (3, 9, 10, 11):
        run_daily(trial, day(number))
    trial.expire_all()
    assert trial.get(TribeSubscription, personal_tribe_id("ben")).status == "ended"
    assert _titles(sent) == []
    # The running Tribe counts, even when the ended Solo Tribe was the last choice.
    trial.query(UserProfile).filter_by(user_id="ben").update({"active_tribe_id": personal_tribe_id("ben")})
    assert packages.billing_tribe_id(trial, "ben") == "fam"


def test_banner_in_the_last_week_is_for_admins(trial: Session):
    assert page_notice(trial, "anna", day(22)) is None
    assert page_notice(trial, "anna", day(23)) == {"kind": "trial", "days": 7, "can_manage": True}
    assert page_notice(trial, "ben", day(23)) is None
    run_daily(trial, day(31))
    assert page_notice(trial, "ben", day(31)) == {"kind": "ended", "can_manage": False}
    assert page_notice(trial, "stranger", day(31)) is None


# ---------------------------------------------------------------------------
# What is closed, and what stays open
# ---------------------------------------------------------------------------


@pytest.fixture
def ended(trial: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    packages.set_status(_row(trial), "ended", day(31))
    trial.commit()
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "anna", "preferred_username": "anna"})
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=trial.get_bind()))
    return trial


def test_uploads_answer_402_with_the_reason(client: TestClient, ended: Session):
    with patch("app.api.files.process_document") as task:
        upload = client.post("/api/ui-upload", files={"file": ("a.pdf", b"%PDF-1.4 test", "application/pdf")})
    link = client.post("/api/process-url", json={"url": "https://example.com/a.pdf"})
    for response in (upload, link):
        assert response.status_code == 402
        assert "keinen aktiven Tarif" in response.json()["detail"]
    task.delay.assert_not_called()


def test_start_page_says_why_and_reading_goes_on(client: TestClient, ended: Session):
    with patch("app.views.base.SessionLocal", sessionmaker(bind=ended.get_bind())):
        page = client.get("/")
        files = client.get("/files")
    assert page.status_code == files.status_code == 200
    assert 'data-package-notice="ended"' in page.text
    assert client.get("/api/files").status_code == 200


def test_mailboxes_are_left_alone_until_the_plan_runs(ended: Session):
    from app.tasks import imap_tasks

    ended.add(
        UserIntegration(
            owner_id="anna",
            direction=IntegrationDirection.SOURCE,
            integration_type="IMAP",
            name="Scanner",
            config='{"host": "imap.example.com", "username": "x"}',
        )
    )
    ended.commit()
    factory = sessionmaker(bind=ended.get_bind())
    with (
        patch.object(imap_tasks, "_get_db_session", factory),
        patch.object(imap_tasks, "pull_inbox", return_value=True) as pull,
        patch("app.utils.encryption.decrypt_value", return_value='{"password": "p"}'),
        patch.object(imap_tasks, "_rotate_accounts", lambda rows, _name: rows),
        patch.object(imap_tasks, "record_poll_success", MagicMock()),
    ):
        ended.query(UserIntegration).update({"credentials": "enc"})
        ended.commit()
        imap_tasks._pull_user_integration_imap()
        pull.assert_not_called()
        packages.set_status(_row(ended), "active")
        ended.commit()
        imap_tasks._pull_user_integration_imap()
        pull.assert_called_once()


def test_watch_folders_are_left_alone_until_the_plan_runs(ended: Session, tmp_path: Path):
    from app.tasks import watch_folder_tasks as watch

    ended.add(
        UserIntegration(
            owner_id="anna",
            direction=IntegrationDirection.SOURCE,
            integration_type="WATCH_FOLDER",
            name="Folder",
            config=f'{{"folder_path": "{tmp_path}"}}',
        )
    )
    ended.commit()
    with (
        patch.object(watch, "_get_db_session", sessionmaker(bind=ended.get_bind())),
        patch.object(watch, "_is_safe_watch_path", return_value=True),
        patch.object(watch, "_load_cache", return_value={}),
        patch.object(watch, "_save_cache"),
        patch.object(watch, "_scan_user_watch_folder", return_value=0) as scan,
    ):
        watch._pull_user_integration_watch_folders()
        scan.assert_not_called()
        packages.set_status(_row(ended), "active")
        ended.commit()
        watch._pull_user_integration_watch_folders()
        scan.assert_called_once()


def test_plan_mail_has_text_and_button(monkeypatch: pytest.MonkeyPatch):
    from app.utils.local_auth import send_plan_mail

    monkeypatch.setattr(settings, "public_base_url", "https://docs.example.com")
    with patch("app.utils.local_auth._smtp_send") as send:
        send_plan_mail("a@example.com", "Title <b>", "Body", "Choose", "en")
    subject, page, plain, address = send.call_args.args
    assert (subject, address) == ("Title <b>", "a@example.com")
    assert "https://docs.example.com/account/plan" in page and "https://docs.example.com/account/plan" in plain
    assert "<b>" not in page
