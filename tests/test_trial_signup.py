"""Signing up on one's own and the first setup with a trial (#1507): who gets in, and what each step does."""

import json
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from app.api.local_auth import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION
from app.config import settings
from app.models import (
    LocalUser,
    Tribe,
    TribeMembership,
    TribeSubscription,
    UserIntegration,
    UserProfile,
)
from app.services.trial_journey import after_sign_in
from app.utils.subscription import seed_default_plans
from app.utils.tribe_scope import personal_tribe_id
from tests.test_tribe_invite_page import JULIA, _google_sign_in, _invite, session, tribe  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration

MIA, BEN = "mia@example.com", "ben@example.com"
GERMAN = {"Accept-Language": "de"}
CONSENT = {
    "accept_terms": True,
    "accept_privacy": True,
    "terms_version": CURRENT_TERMS_VERSION,
    "privacy_version": CURRENT_PRIVACY_VERSION,
}


@pytest.fixture
def hosted(client, db_session, session, monkeypatch):  # noqa: F811 - the fixture imported above
    """A server for many people: sign-up is open and new accounts start with a trial."""
    values = {
        "multi_user_enabled": True,
        "tribe_billing_enabled": True,
        "home_mode": False,
        "allow_local_signup": True,
        "allow_social_signup": True,
        "signup_invite_codes": None,
        "ui_interface_mode": "default_new",
        "email_host": "smtp.example.com",
        "public_base_url": "https://app.example.com",
        "dropbox_app_key": "key",
        "dropbox_app_secret": "secret",
        "dropbox_allow_global_credentials_for_integrations": True,
        "google_drive_client_id": "google",
        "google_drive_client_secret": "secret",
        "onedrive_client_id": None,
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    seed_default_plans(db_session)
    return client


def _sign_up(client, email: str = MIA, **more):
    body = {
        "email": email,
        "username": email.split("@", maxsplit=1)[0],
        "password": "password1",
        "password_confirm": "password1",
    }
    with patch("app.utils.local_auth._smtp_send") as mail:
        answer = client.post("/api/auth/signup", json={**body, **CONSENT, **more}, headers=GERMAN)
    return answer, mail


def _link(mail) -> str:
    """Return the path of the confirmation link in the mail, which never names the host of the request."""
    text = mail.call_args.args[2]
    link = urlsplit(next(line for line in text.splitlines() if "/verify-email" in line))
    assert link.netloc == "app.example.com"
    return f"{link.path}?{link.query}"


def _confirmed(client, email: str = MIA) -> None:
    answer, mail = _sign_up(client, email)
    assert answer.status_code == 201, answer.text
    with patch("app.utils.notification.notify_user_signup"):
        assert client.get(_link(mail), follow_redirects=False).headers["location"].endswith("/onboarding")


def _packages(db) -> dict[str, str]:
    return {row.tribe_id: row.status for row in db.query(TribeSubscription)}


def _journey(db, user: str = MIA) -> dict:
    db.expire_all()
    return json.loads(db.query(UserProfile).filter_by(user_id=user).one().onboarding_journey_state)


# ── Who may create an account ──


@pytest.mark.parametrize("interface", ["off", "default_new"])
def test_closed_sign_up_says_so_and_offers_nothing_else(hosted, monkeypatch, interface):
    monkeypatch.setattr(settings, "allow_local_signup", False)
    monkeypatch.setattr(settings, "ui_interface_mode", interface)
    page = hosted.get("/signup", headers=GERMAN)
    assert page.status_code == 200
    assert "Die Registrierung ist geschlossen" in page.text
    for offer in ('name="email"', 'name="code"', "/social-login/"):
        assert offer not in page.text
    answer, mail = _sign_up(hosted)
    assert (answer.status_code, answer.json()["detail"]) == (403, "Die Registrierung ist geschlossen.")
    mail.assert_not_called()


@pytest.mark.parametrize("interface", ["off", "default_new"])
def test_invitation_code(hosted, session, monkeypatch, interface):  # noqa: F811
    monkeypatch.setattr(settings, "signup_invite_codes", "winter, spring")
    monkeypatch.setattr(settings, "ui_interface_mode", interface)
    page = hosted.get("/signup", headers=GERMAN).text
    assert 'name="code"' in page and 'name="email"' not in page
    assert _sign_up(hosted)[0].status_code == 403
    assert _sign_up(hosted, invite_code="summer")[0].status_code == 403

    wrong = hosted.post("/signup/code", data={"code": "summer"}, headers=GERMAN)
    assert wrong.status_code == 403 and "Dieser Einladungscode ist nicht gültig." in wrong.text
    assert hosted.post("/signup/code", data={"code": " spring "}, follow_redirects=False).status_code == 303
    assert "spring" not in str(session)
    assert 'name="email"' in hosted.get("/signup").text

    # A code that the operator took off the list no longer helps those who entered it before.
    monkeypatch.setattr(settings, "signup_invite_codes", "winter")
    assert 'name="email"' not in hosted.get("/signup").text
    assert _sign_up(hosted)[0].status_code == 403
    assert _sign_up(hosted, invite_code="winter")[0].status_code == 201


@pytest.mark.parametrize(
    ("switch", "codes", "reason"),
    [(False, None, "auth.signup_no_account"), (True, "winter", "auth.signup_code_first")],
)
def test_provider_sign_in_creates_no_account(hosted, db_session, session, monkeypatch, switch, codes, reason):  # noqa: F811
    monkeypatch.setattr(settings, "allow_social_signup", switch)
    monkeypatch.setattr(settings, "signup_invite_codes", codes)
    refused = _google_sign_in(db_session, session, "g-1", MIA)
    assert refused.headers["location"] == f"/login?error_key={reason}"
    assert "user" not in session
    assert db_session.query(UserProfile).filter_by(user_id="g-1").count() == 0

    # Whoever has an account gets in as before.
    db_session.add(UserProfile(user_id="g-2", onboarding_completed=True))
    db_session.commit()
    _google_sign_in(db_session, session, "g-2", BEN)
    assert session["user"]["sub"] == "g-2"


def test_invited_person_gets_in_by_provider(hosted, db_session, session, tribe, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "allow_social_signup", False)
    with patch("app.utils.tribe_subscriptions.free_seat_missing", return_value=None):
        _page, mailed = _invite(hosted, session, tribe)
    hosted.get(mailed)
    _google_sign_in(db_session, session, "g-julia", "julia.private@example.com")
    assert "user" in session


# ── The link in the mail ──


def test_link_signs_in_once_and_starts_the_trial(hosted, db_session, session):  # noqa: F811
    answer, mail = _sign_up(hosted)
    assert answer.json()["message"].startswith("Wir haben dir")
    assert mail.call_args.args[0] == "Bestätige dein DocuElevate-Konto"
    assert _packages(db_session) == {}  # nothing starts before the address is confirmed
    with patch("app.utils.notification.notify_user_signup") as told:
        hosted.get(_link(mail), follow_redirects=False)
    assert session["user"]["sub"] == MIA
    told.assert_called_once()
    assert _packages(db_session) == {personal_tribe_id(MIA): "trial"}

    session.clear()
    again = hosted.get(_link(mail), follow_redirects=False)
    assert again.headers["location"] == "/login?error_key=auth.verify_link_invalid"
    assert "user" not in session


def test_invited_person_skips_tribe_and_plan(hosted, db_session, session, tribe):  # noqa: F811
    """Also when the mail is opened in another browser, which does not know the invitation."""
    with patch("app.utils.tribe_subscriptions.free_seat_missing", return_value=None):
        page, _mailed = _invite(hosted, session, tribe, "new@example.com")
        hosted.get(page)
        answer, mail = _sign_up(hosted, "new@example.com")
        assert answer.status_code == 201
        assert parse_qs(urlsplit(_link(mail)).query)["invite"]
        session.clear()
        with patch("app.utils.notification.notify_user_signup"):
            hosted.get(_link(mail), follow_redirects=False)
    assert db_session.query(TribeMembership).filter_by(tribe_id=tribe.id, user_id="new@example.com").count() == 1
    assert personal_tribe_id("new@example.com") not in _packages(db_session)
    setup = hosted.get("/onboarding", headers=GERMAN).text
    assert 'name="tribe_name"' not in setup and 'name="subscription_tier"' not in setup


def test_operator_switched_the_account_off(hosted, db_session):
    """Neither a new password nor a new confirmation mail switches it on again."""
    db_session.add(
        LocalUser(
            email=MIA,
            username="mia",
            hashed_password="x",
            is_active=False,
            password_reset_token="reset",
            password_reset_sent_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()
    with patch("app.utils.local_auth._smtp_send") as mail:
        for path in ("request-password-reset", "resend-verification"):
            assert hosted.post(f"/api/auth/{path}", json={"email": MIA}).status_code == 200
    mail.assert_not_called()
    body = {"token": "reset", "new_password": "password2", "new_password_confirm": "password2"}
    assert hosted.post("/api/auth/reset-password", json=body).status_code == 400
    assert db_session.query(LocalUser).one().is_active is False


# ── The setup ──


def test_setup_has_four_steps_and_asks_nothing_twice(hosted, db_session):
    _confirmed(hosted)
    page = hosted.get("/onboarding", headers=GERMAN).text
    assert [f'data-step="{step}"' in page for step in range(1, 9)] == [
        False,
        True,
        True,
        False,
        False,
        True,
        False,
        True,
    ]
    assert 'name="accepted"' not in page  # agreed when signing up
    assert "Zahlungsdaten brauchst du nicht" in page
    assert 'data-connect="dropbox"' in page and 'data-connect="google_drive"' in page
    assert 'data-connect="onedrive"' not in page  # the operator did not set it up
    done = hosted.post("/api/onboarding/complete", json={"next_step": "start"})
    assert done.json()["redirect_url"] == "/"


def test_provider_account_agrees_in_the_first_step(hosted, db_session, session):  # noqa: F811
    _google_sign_in(db_session, session, "g-1", MIA)
    assert _packages(db_session) == {personal_tribe_id("g-1"): "trial"}
    assert 'name="accepted"' in hosted.get("/onboarding").text
    refused = hosted.post("/api/onboarding/profile", json={"display_name": "Mia", **CONSENT, "accept_terms": False})
    assert refused.status_code == 422
    assert hosted.post("/api/onboarding/complete", json={}).status_code == 422
    assert hosted.post("/api/onboarding/profile", json={"display_name": "Mia", **CONSENT}).status_code == 200
    assert 'name="accepted"' not in hosted.get("/onboarding").text
    assert hosted.post("/api/onboarding/complete", json={}).status_code == 200


def test_going_back_changes_the_tribe_instead_of_founding_another(hosted, db_session):
    _confirmed(hosted)

    def choose(mode: str, name: str | None = None) -> None:
        answer = hosted.post("/api/onboarding/profile", json={"space_mode": mode, "tribe_name": name})
        assert answer.status_code == 200, answer.text

    def founded() -> list[str]:
        db_session.expire_all()
        return [row.name for row in db_session.query(Tribe) if row.id != personal_tribe_id(MIA)]

    choose("shared", "Ahornweg")
    [package] = _packages(db_session)
    assert package != personal_tribe_id(MIA)  # the trial moved to the Tribe
    choose("shared", "Lindenweg")
    assert founded() == ["Lindenweg"]
    assert _packages(db_session) == {package: "trial"}
    choose("personal")
    assert founded() == []
    assert _packages(db_session) == {personal_tribe_id(MIA): "trial"}

    # With somebody else in it, it stays.
    choose("shared", "Ahornweg")
    tribe_id = _journey(db_session)["selected_tribe_id"]
    row = db_session.get(Tribe, tribe_id)
    db_session.add(TribeMembership(tenant_id=row.tenant_id, tribe_id=tribe_id, user_id=BEN, role="member"))
    db_session.commit()
    choose("personal")
    assert founded() == ["Ahornweg"]


def test_somebody_else_cannot_take_over_a_tribe_by_its_name(hosted, db_session, session):  # noqa: F811
    _confirmed(hosted)
    hosted.post("/api/onboarding/profile", json={"space_mode": "shared", "tribe_name": "Ahornweg"})
    session.clear()
    _confirmed(hosted, BEN)
    answer = hosted.post("/api/onboarding/profile", json={"space_mode": "shared", "tribe_name": "Ahornweg"})
    assert answer.status_code == 409
    assert db_session.query(TribeMembership).filter_by(user_id=BEN, role="admin").count() == 1  # only the own one


# ── One storage ──


def _connect(client, provider: str = "dropbox"):
    with patch("app.api.dropbox.store_pending_oauth"):
        return client.post("/api/onboarding/destination", json={"provider": provider})


def test_storage_is_paused_until_the_sign_in_worked(hosted, db_session, session):  # noqa: F811
    _confirmed(hosted)
    assert _connect(hosted).json()["url"].startswith("https://www.dropbox.com/oauth2/authorize?")
    row = db_session.query(UserIntegration).one()
    assert (row.owner_id, row.is_active, row.credentials) == (MIA, False, None)

    cancelled = hosted.get("/dropbox-callback?error=access_denied&error_description=<b>no</b>", headers=GERMAN).text
    assert "Du hast die Anmeldung bei Dropbox abgebrochen" in cancelled and "<b>no</b>" not in cancelled
    assert 'href="/onboarding"' in cancelled

    _connect(hosted)  # the second try uses the same row
    pending = {"owner_id": MIA, "integration_id": row.id, "use_operator_app": True, "redirect_uri": "https://x"}
    with (
        patch("app.api.dropbox.consume_pending_oauth", return_value=pending),
        patch("app.api.dropbox.exchange_oauth_token", return_value={"refresh_token": "r"}),
    ):
        state = session["dropbox_oauth"]["state"]
        answer = hosted.post("/api/dropbox/exchange-token", data={"code": "c", "state": state})
    assert answer.status_code == 200, answer.text
    db_session.expire_all()
    row = db_session.query(UserIntegration).one()
    assert row.is_active is True and row.credentials
    page = hosted.get("/onboarding", headers=GERMAN).text
    assert "Verbunden: Dropbox" in page and 'data-connect="dropbox"' not in page


def test_storage_of_somebody_else_is_never_used(hosted, db_session, session):  # noqa: F811
    _confirmed(hosted)
    _connect(hosted)
    session.clear()
    _confirmed(hosted, BEN)
    _connect(hosted)
    assert sorted(row.owner_id for row in db_session.query(UserIntegration)) == [BEN, MIA]


def test_storage_needs_an_account_and_the_operators_app(hosted):
    assert _connect(hosted).status_code == 401
    _confirmed(hosted)
    assert _connect(hosted, "onedrive").status_code == 404
    assert _connect(hosted, "webdav").status_code == 422


def test_start_page_shows_what_is_left(hosted, db_session):
    _confirmed(hosted)
    hosted.post("/api/onboarding/complete", json={"next_step": "start"})
    assert 'id="setup-checklist"' in hosted.get("/").text
    hosted.post("/api/onboarding/start-checklist", json={"action": "dismiss"})
    assert 'id="setup-checklist"' not in hosted.get("/").text


def test_after_the_setup_a_sign_in_leads_to_the_folder(hosted, db_session):
    """During the setup the standard folder is used, later the person chooses one."""
    _confirmed(hosted)
    assert after_sign_in(db_session, MIA, 7) == "/onboarding"
    hosted.post("/api/onboarding/complete", json={})
    assert after_sign_in(db_session, MIA, 7) == "/integrations/7/folder"
