"""Invitation mail for members, app link, code by mail and reminder (#1595)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.auth import login
from app.config import settings
from app.models import (
    ApiToken,
    AppWelcome,
    AuditLog,
    FileRecord,
    LoginIdentity,
    TribeInvitation,
    TribeMembership,
    UserProfile,
    UserSession,
)
from app.services import app_welcome
from app.services.app_welcome import CODE_DELAY, CODE_LIFETIME, REMIND_AFTER, RESEND_AFTER, send_due_mails
from app.utils.log_masking import mask_feed_path
from tests.test_tribes_api import _shared_tribe

JULIA = "julia@example.com"
STORE = "https://apps.example.com/docuelevate"
GOOGLE = {"google": {"name": "Google", "icon": "fab fa-google", "color": "red"}}
CALLBACK = "docuelevate://callback"


@pytest.fixture
def session():
    """One browser session, with the app offered and mails going into a list."""
    data: dict = {}
    with (
        patch("starlette.requests.Request.session", new_callable=lambda: property(lambda self: data)),
        patch.object(settings, "auth_enabled", True),
        patch.object(settings, "multi_user_enabled", True),
        patch.object(settings, "session_secret", "s" * 40),
        patch.object(settings, "qr_login_enabled", True),
        patch.object(settings, "mobile_app_url", STORE),
        patch.object(settings, "public_base_url", "https://docs.example.com"),
        patch.object(settings, "email_host", "smtp.example.com"),
        patch("app.auth.SOCIAL_PROVIDERS", GOOGLE),
        patch("app.auth.get_current_user", side_effect=lambda request: data.get("user")),
    ):
        yield data


@pytest.fixture
def mails(db_session):
    """Every mail as ``(subject, html, plain, recipient, reply_to)``; background work uses the test database."""
    sent: list[tuple[str, str, str, str, str | None]] = []

    def record(subject, html_body, plain_body, recipient, art=None, reply_to=None):
        sent.append((subject, html_body, plain_body, recipient, reply_to))

    with patch("app.utils.local_auth._smtp_send", side_effect=record), patch("app.database.SessionLocal") as factory:
        factory.return_value.__enter__.return_value = db_session
        yield sent


@pytest.fixture
def tribe(db_session):
    tribe = _shared_tribe(db_session)
    db_session.add_all(
        [
            UserProfile(user_id="admin", display_name="Christian", contact_email="christian@example.com"),
            UserProfile(user_id=JULIA, display_name="Julia", preferred_language="de"),
            TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe.id, user_id=JULIA, role="member"),
        ]
    )
    db_session.commit()
    return tribe


def _document(db_session, tribe, owner: str, name: str = "geheim.pdf") -> None:
    db_session.add(
        FileRecord(
            owner_id=owner,
            tenant_id=tribe.tenant_id,
            tribe_id=tribe.id,
            filehash=name,
            local_filename=f"/{name}",
            original_filename=name,
            file_size=1,
        )
    )
    db_session.commit()


def _invite(client, session, tribe, invitee: str = JULIA) -> None:
    session["user"] = {"sub": "admin", "name": "Christian"}
    response = client.post(f"/api/tribes/{tribe.id}/invitations", json={"invitee_id": invitee})
    assert response.status_code == 201, response.text
    assert response.json()["email_sent"] is True
    session.clear()


def _later(db_session, by: timedelta) -> None:
    """Let time pass by moving everything that already happened into the past."""
    db_session.expire_all()
    for row in db_session.query(AppWelcome).all():
        for column in ("clicked_at", "code_sent_at", "code_expires_at", "reminded_at"):
            if getattr(row, column):
                setattr(row, column, getattr(row, column) - by)
    db_session.commit()


def _click(client, mail) -> None:
    link = re.search(r"https://docs\.example\.com(/go/app/\S+)", mail[2]).group(1)
    response = client.get(link, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (302, STORE)


def _code(mail) -> str:
    return re.search(r"\b[2-9A-Z]{4}-[2-9A-Z]{4}\b", mail[2]).group(0)


def _login_page_offers_code(session: dict) -> bool:
    """Open the sign-in page. The test app has no such route, because sign-in is off when it is loaded."""
    request = MagicMock(session=session, query_params={}, headers={}, cookies={})
    with patch("app.auth.templates.TemplateResponse") as page:
        asyncio.run(login(request))
    return page.call_args.kwargs["context"]["app_code_login"]


@pytest.fixture
def code(client, session, tribe, mails, db_session) -> str:
    """The code Julia got after her click; the app's sign-in window is open."""
    _invite(client, session, tribe)
    _click(client, mails[0])
    _later(db_session, CODE_DELAY)
    assert send_due_mails(db_session) == {"codes": 1, "reminders": 0}
    session["mobile_redirect_uri"] = CALLBACK
    return _code(mails[-1])


@pytest.mark.integration
class TestInvitationMail:
    def test_member_mail_in_the_language_of_the_member(self, client, session, tribe, mails, db_session):
        _document(db_session, tribe, JULIA)
        _document(db_session, tribe, JULIA, "zwei.pdf")
        _document(db_session, tribe, "admin", "fremd.pdf")
        _invite(client, session, tribe)
        subject, html_body, plain, recipient, reply_to = mails[0]
        assert subject == "Christian gibt dir Zugang zu deinen Dokumenten"
        assert (recipient, reply_to) == (JULIA, "christian@example.com")
        assert '<html lang="de">' in html_body
        for text in (html_body, plain):
            assert "2 Dokumente liegen schon für dich bereit" in text
            assert "Du musst nichts einrichten" in text and "Google" in text
            assert "registriere" not in text
            assert "geheim" not in text and "zwei" not in text

    def test_no_line_about_documents_without_documents(self, client, session, tribe, mails, db_session):
        db_session.query(UserProfile).filter_by(user_id=JULIA).update({"preferred_language": "en"})
        db_session.commit()
        _invite(client, session, tribe)
        assert "waiting for you" not in mails[0][2]
        assert "You do not need to set anything up" in mails[0][2]

    def test_new_person_gets_the_general_mail_without_the_app(self, client, session, tribe, mails, db_session):
        with patch.object(settings, "allow_local_signup", False):
            _invite(client, session, tribe, "new@example.com")
        assert "register" not in mails[0][2] and "/go/app/" not in mails[0][2]
        assert db_session.query(AppWelcome).count() == 0
        with patch.object(settings, "allow_local_signup", True):
            _invite(client, session, tribe, "newer@example.com")
        assert "register" in mails[1][2]

    def test_app_is_offered_only_when_a_link_is_configured(self, client, session, tribe, mails, db_session):
        with patch.object(settings, "mobile_app_url", None):
            _invite(client, session, tribe)
            assert client.get("/app-login", follow_redirects=False).headers["location"] == "/login"
        assert "/go/app/" not in mails[0][2]
        assert db_session.query(AppWelcome).count() == 0


@pytest.mark.integration
class TestCodeMail:
    def test_first_click_sends_one_code(self, client, session, tribe, mails, db_session):
        _invite(client, session, tribe)
        assert send_due_mails(db_session)["codes"] == 0, "nobody clicked yet"
        _click(client, mails[0])
        assert send_due_mails(db_session)["codes"] == 0, "time to install the app"
        _later(db_session, CODE_DELAY)
        _click(client, mails[0])
        assert send_due_mails(db_session)["codes"] == 1
        _click(client, mails[0])
        assert send_due_mails(db_session)["codes"] == 0
        assert len(mails) == 2
        assert mails[1][3] == JULIA
        assert any(word == settings.public_base_url for word in mails[1][2].split()), "the app needs this server"

    def test_one_reminder_then_silence(self, client, code, mails, db_session):
        _later(db_session, REMIND_AFTER)
        assert send_due_mails(db_session) == {"codes": 0, "reminders": 1}
        assert _code(mails[-1]) != code
        _later(db_session, REMIND_AFTER)
        assert send_due_mails(db_session) == {"codes": 0, "reminders": 0}

    def test_no_reminder_after_signing_in(self, client, code, mails, db_session):
        assert client.post("/app-login", data={"code": code}, follow_redirects=False).status_code == 303
        _later(db_session, REMIND_AFTER)
        assert send_due_mails(db_session) == {"codes": 0, "reminders": 0}

    @pytest.mark.parametrize("change", ["revoked", "expired", "has_login", "inviter_lost_the_right"])
    def test_nothing_is_sent_or_claimed_any_more(self, client, code, mails, db_session, change):
        if change == "revoked":
            db_session.query(TribeInvitation).update({"revoked_at": datetime.now(timezone.utc)})
        elif change == "expired":
            db_session.query(TribeInvitation).update({"expires_at": datetime.now(timezone.utc) - timedelta(1)})
        elif change == "has_login":
            db_session.add(LoginIdentity(provider="google", subject="1", owner_id=JULIA))
        else:
            db_session.query(TribeMembership).filter_by(user_id="admin").update({"role": "member"})
        db_session.commit()
        assert client.post("/app-login", data={"code": code}).status_code == 400
        _later(db_session, REMIND_AFTER)
        assert send_due_mails(db_session)["reminders"] == 0
        assert db_session.query(ApiToken).count() == 0

    def test_new_code_on_request(self, client, session, code, mails, db_session):
        sent = len(mails)
        answers = set()
        for address in ("nobody@example.com", "admin", JULIA):
            response = client.post("/app-login/code", data={"email": address})
            answers.add((response.status_code, response.text))
        assert len(answers) == 1, "the answer does not tell who was invited"
        assert len(mails) == sent, "not again within two minutes"
        _later(db_session, RESEND_AFTER)
        client.post("/app-login/code", data={"email": " Julia@Example.com "})
        assert len(mails) == sent + 1
        assert client.post("/app-login", data={"code": code}).status_code == 400, "the old code is replaced"
        assert client.post("/app-login", data={"code": _code(mails[-1])}, follow_redirects=False).status_code == 303


@pytest.mark.integration
class TestSignIn:
    def test_code_signs_the_app_in_but_not_the_browser(self, client, session, code, mails, db_session):
        assert _login_page_offers_code(session)
        assert "one-time-code" in client.get("/app-login").text
        typed = f" {code.replace('-', ' ').lower()} "
        response = client.post(
            "/app-login", data={"code": typed}, headers={"User-Agent": "Mozilla (iPhone)"}, follow_redirects=False
        )
        assert response.status_code == 303
        assert response.headers["location"].startswith(f"{CALLBACK}?token=de_")
        assert "user" not in session and "mobile_redirect_uri" not in session
        assert db_session.query(UserSession).count() == 0
        token = db_session.query(ApiToken).one()
        assert token.owner_id == JULIA and "app" in token.scopes and "*" not in token.scopes

        session["mobile_redirect_uri"] = CALLBACK
        assert client.post("/app-login", data={"code": code}).status_code == 400, "works once"

        actions = {row.action for row in db_session.query(AuditLog).all()}
        assert {"app_code_sent", "app_code_claimed"} <= actions
        assert code not in str([row.details for row in db_session.query(AuditLog).all()])

    def test_code_expires(self, client, code, db_session):
        _later(db_session, CODE_LIFETIME)
        assert client.post("/app-login", data={"code": code}).status_code == 400

    def test_only_inside_the_app(self, client, session, code, db_session):
        del session["mobile_redirect_uri"]
        assert 'name="code"' not in client.get("/app-login").text
        assert not _login_page_offers_code(session)
        assert client.post("/app-login", data={"code": code}).status_code == 400
        assert db_session.query(ApiToken).count() == 0

    def test_used_at_the_same_moment(self, client, code, db_session):
        real = app_welcome._invitation_of

        def other_phone_first(db, welcome):
            invitation = real(db, welcome)
            db.query(AppWelcome).update({"code_hash": None}, synchronize_session=False)
            db.commit()
            return invitation

        with patch.object(app_welcome, "_invitation_of", side_effect=other_phone_first):
            assert client.post("/app-login", data={"code": code}).status_code == 400
        assert db_session.query(ApiToken).count() == 0

    def test_attempts_are_limited(self, client, session, code):
        with patch("app.middleware.rate_limit.check_auth_rate_limit", return_value=60):
            assert client.post("/app-login", data={"code": "AAAA-AAAA"}).status_code == 429
            assert client.post("/app-login/code", data={"email": JULIA}).status_code == 429

    def test_mail_disconnects_the_phone(self, client, session, code, mails, db_session, tribe):
        client.post("/app-login", data={"code": code}, follow_redirects=False)
        subject, _, plain, recipient, _ = mails[-1]
        assert recipient == JULIA and "Handy" in subject and "mit dem Code aus deiner Mail" in plain
        link = re.search(r"https://docs\.example\.com(/app-login/disconnect/\S+)", plain).group(1)

        assert client.get(link).status_code == 200
        assert db_session.query(ApiToken).one().is_active, "opening the link alone changes nothing"
        assert client.post(link[:-1] + ("0" if link[-1] != "0" else "1")).status_code == 404
        assert db_session.query(ApiToken).one().is_active
        assert client.post(link).status_code == 200
        db_session.expire_all()
        assert not db_session.query(ApiToken).one().is_active

    def test_admin_sees_and_disconnects_the_phone(self, client, session, code, db_session, tribe):
        client.post("/app-login", data={"code": code}, follow_redirects=False)
        session["user"] = {"sub": "admin"}
        member = db_session.query(TribeMembership).filter_by(user_id=JULIA).one()
        devices = f"/api/tribes/{tribe.id}/members/{member.id}/devices"
        (phone,) = client.get(devices).json()
        assert client.delete(f"{devices}/{phone['token_id']}").status_code == 200
        assert client.get(devices).json() == []


@pytest.mark.integration
def test_database_and_log_do_not_hold_the_secrets(client, session, tribe, mails, db_session):
    _invite(client, session, tribe)
    link = re.search(r"/go/app/(\S+)", mails[0][2])
    row = db_session.query(AppWelcome).one()
    assert link.group(1) not in (row.link_hash, row.code_hash)
    assert link.group(1) not in mask_feed_path(f"GET {link.group(0)} HTTP/1.1")
    assert mask_feed_path("POST /app-login/disconnect/7/abc") == "POST /app-login/disconnect/7/[REDACTED]"


@pytest.mark.integration
def test_sso_auto_login_leaves_room_for_the_code(session):
    session["mobile_redirect_uri"] = CALLBACK
    with patch.object(settings, "sso_auto_login", True), patch("app.auth.OAUTH_CONFIGURED", True):
        assert _login_page_offers_code(session)


@pytest.mark.integration
def test_unknown_app_link_looks_the_same(client, session, db_session):
    response = client.get("/go/app/unknown", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (302, STORE)
