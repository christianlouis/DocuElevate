"""Invitation page, acceptance after sign-in and the first login of a profile (#1593, #1594)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request

from app.config import settings
from app.database import Base
from app.models import (
    AuditLog,
    FileRecord,
    LocalUser,
    LoginIdentity,
    TribeInvitation,
    TribeMembership,
    UserIntegration,
    UserProfile,
)
from app.services import tribe_invitations as invitations
from app.utils.log_masking import mask_feed_path
from tests.test_tribes_api import _shared_tribe

JULIA = "julia@example.com"
GOOGLE = {"google": {"name": "Google", "icon": "fab fa-google", "color": "red"}}


@pytest.fixture
def session():
    """One browser session shared by all requests of a test, with sign-in switched on."""
    data: dict = {}
    with (
        patch("starlette.requests.Request.session", new_callable=lambda: property(lambda self: data)),
        patch.object(settings, "auth_enabled", True),
        patch.object(settings, "session_secret", "s" * 40),
        patch("app.auth.get_current_user", side_effect=lambda request: data.get("user")),
        patch("app.auth.SOCIAL_PROVIDERS", GOOGLE),
    ):
        yield data


@pytest.fixture
def tribe(db_session):
    tribe = _shared_tribe(db_session)
    db_session.add(UserProfile(user_id="admin", display_name="Christian"))
    db_session.commit()
    return tribe


@pytest.fixture
def julia(db_session, tribe):
    """A member who exists only as a profile, with a document and a destination."""
    db_session.add_all(
        [
            UserProfile(user_id=JULIA, display_name="Julia"),
            TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe.id, user_id=JULIA, role="member"),
            FileRecord(
                owner_id=JULIA,
                tenant_id=tribe.tenant_id,
                tribe_id=tribe.id,
                is_private=True,
                filehash="h",
                local_filename="/x.pdf",
                original_filename="x.pdf",
                file_size=1,
            ),
            UserIntegration(owner_id=JULIA, direction="DESTINATION", integration_type="DROPBOX", name="Dropbox"),
        ]
    )
    db_session.commit()


def _invite(client, session, tribe, invitee: str = JULIA) -> tuple[str, str]:
    """Create an invitation as the Tribe admin and return the link shown to the admin and the one in the mail."""
    session["user"] = {"sub": "admin", "email": "admin@example.com", "name": "Christian"}
    with (
        patch.object(settings, "email_host", "smtp.example.com"),
        patch("app.utils.local_auth.send_tribe_invitation_email") as mail,
    ):
        response = client.post(f"/api/tribes/{tribe.id}/invitations", json={"invitee_id": invitee})
    assert response.status_code == 201, response.text
    assert response.json()["email_sent"] is True
    session.clear()
    mailed = mail.call_args.args[3]
    return f"/invite/{response.json()['token']}", mailed[mailed.index("/invite/") :]


def _google_sign_in(db_session, session, sub: str, email: str):
    """Run the provider callback as Google would trigger it."""
    import asyncio

    from app.auth import social_callback

    request = MagicMock(spec=Request)
    request.session = session
    request.headers = {}
    request.client = None
    client = MagicMock()
    client.authorize_access_token = AsyncMock(return_value={"userinfo": {"sub": sub, "email": email, "name": "J"}})
    with patch("app.auth.oauth") as oauth, patch("app.utils.notification.notify_user_signup"):
        oauth.google = client
        return asyncio.run(social_callback(request, "google", db=db_session))


@pytest.mark.integration
class TestInvitationPage:
    def test_secret_leaves_the_address_bar(self, client, session, tribe):
        link, _mail = _invite(client, session, tribe)
        response = client.get(link, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/invite"
        assert response.headers["cache-control"] == "no-store"

        page = client.get("/invite")
        assert page.status_code == 200
        assert "Christian" in page.text and tribe.name in page.text
        assert link.rsplit("/", 1)[1] not in page.text

    def test_signing_in_accepts_the_invitation(self, client, session, tribe, db_session):
        link, _mail = _invite(client, session, tribe)
        client.get(link)
        assert 'href="/login"' in client.get("/invite").text

        response = _google_sign_in(db_session, session, "google-julia", JULIA)

        assert response.headers["location"] == "/onboarding"
        membership = db_session.query(TribeMembership).filter_by(tribe_id=tribe.id, user_id="google-julia").one()
        assert membership.role == "member"
        assert invitations.SESSION_KEY not in session

    @pytest.mark.parametrize("case", ["unknown", "expired", "revoked", "foreign"])
    def test_unusable_links_look_the_same(self, client, session, tribe, db_session, case):
        link, _mail = _invite(client, session, tribe)
        row = db_session.query(TribeInvitation).one()
        if case == "unknown":
            link = "/invite/" + "x" * 43
        elif case == "expired":
            row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        elif case == "revoked":
            row.revoked_at = datetime.now(timezone.utc)
        db_session.commit()
        client.get(link)
        _google_sign_in(db_session, session, "google-mallory", "mallory@example.com")

        page = client.get("/invite")
        assert page.status_code == 404
        assert tribe.name not in page.text
        assert "no longer valid, or it was meant for another address" in page.text
        client.post("/invite/accept")
        assert db_session.query(TribeMembership).filter_by(tribe_id=tribe.id).count() == 1

    def test_link_from_the_mail_may_be_accepted_with_another_address(self, client, session, tribe, db_session):
        _link, mail = _invite(client, session, tribe)
        client.get(mail)
        _google_sign_in(db_session, session, "google-julia", "private@example.net")
        # Not by itself: the person confirms with which account.
        assert db_session.query(TribeMembership).filter_by(tribe_id=tribe.id).count() == 1

        assert "private@example.net" in client.get("/invite").text
        assert client.post("/invite/accept", follow_redirects=False).headers["location"] == "/"
        assert db_session.query(TribeMembership).filter_by(user_id="google-julia", tribe_id=tribe.id).count() == 1

    def test_token_is_masked_in_logs(self):
        assert mask_feed_path("GET /invite/abc-DEF_1?m=ff HTTP/1.1") == "GET /invite/[REDACTED] HTTP/1.1"
        assert mask_feed_path("/invite/with/google") == "/invite/with/google"
        assert mask_feed_path("/invite") == "/invite"


@pytest.mark.integration
class TestFirstLoginOfAProfile:
    def test_new_login_opens_the_existing_profile(self, client, session, tribe, julia, db_session):
        _link, mail = _invite(client, session, tribe)
        client.get(mail)
        assert 'href="/invite/with/google"' in client.get("/invite").text
        response = client.get("/invite/with/google", follow_redirects=False)
        assert response.headers["location"] == "/social-login/google"

        _google_sign_in(db_session, session, "google-123", "private@example.net")

        assert session["user"]["sub"] == JULIA
        assert session["user"]["name"] == "Julia"
        assert session["user"]["is_admin"] is False
        assert db_session.query(TribeInvitation).one().accepted_by == JULIA
        assert db_session.query(TribeMembership).filter_by(tribe_id=tribe.id, user_id=JULIA).count() == 1
        assert db_session.query(UserProfile).filter_by(user_id="google-123").count() == 0
        event = db_session.query(AuditLog).filter_by(action="login_connected").one()
        assert "google-123" not in str(event.details)

        with patch.object(settings, "multi_user_enabled", True):
            files = client.get("/api/files").json()["files"]
        assert [f["original_filename"] for f in files] == ["x.pdf"]

        # The next sign-in, without any invitation, opens the same profile.
        session.clear()
        _google_sign_in(db_session, session, "google-123", "private@example.net")
        assert session["user"]["sub"] == JULIA

    def test_mails_keep_going_to_the_profile_address(self, client, session, tribe, julia, db_session):
        """The Google address is only for signing in: DocuElevate neither stores it nor writes to it."""
        _link, mail = _invite(client, session, tribe)
        client.get(mail)
        client.get("/invite/with/google", follow_redirects=False)
        _google_sign_in(db_session, session, "google-123", "private@example.net")

        assert session["user"]["email"] == JULIA
        account = client.get("/api/profile").json()
        assert account["user_id"] == JULIA and account["contact_email"] is None
        for table in Base.metadata.sorted_tables:
            for row in db_session.execute(table.select()):
                assert "private@example.net" not in str(tuple(row)), table.name

    def test_link_copied_by_the_admin_cannot_open_the_profile(self, client, session, tribe, julia, db_session):
        link, _mail = _invite(client, session, tribe)
        client.get(link + "?m=" + "0" * 64)
        page = client.get("/invite").text
        assert "/invite/with/" not in page
        assert "open the link in the invitation mail" in page
        assert client.get("/invite/with/google", follow_redirects=False).headers["location"] == "/invite"

        _google_sign_in(db_session, session, "google-admin", "admin@example.com")
        assert session["user"]["sub"] == "google-admin"
        assert db_session.query(LoginIdentity).count() == 0

    def test_signing_in_past_the_page_connects_nothing(self, client, session, tribe, julia, db_session):
        _link, mail = _invite(client, session, tribe)
        client.get(mail)
        _google_sign_in(db_session, session, "google-other", "other@example.com")
        assert session["user"]["sub"] == "google-other"
        assert client.get("/invite").status_code == 404
        client.post("/invite/accept")
        assert db_session.query(TribeInvitation).one().accepted_at is None

    def test_account_with_own_documents_is_not_connected(self, client, session, tribe, julia, db_session):
        db_session.add(
            FileRecord(owner_id="google-9", filehash="z", local_filename="/z", original_filename="z", file_size=1)
        )
        db_session.commit()
        _link, mail = _invite(client, session, tribe)
        client.get(mail)
        client.get("/invite/with/google", follow_redirects=False)
        _google_sign_in(db_session, session, "google-9", "other@example.com")
        assert session["user"]["sub"] == "google-9"
        assert db_session.query(LoginIdentity).count() == 0

    def test_member_with_a_login_cannot_be_invited_again(self, client, session, tribe, julia, db_session):
        db_session.add(LocalUser(email=JULIA, username="julia", hashed_password="x"))
        db_session.commit()
        session["user"] = {"sub": "admin"}
        response = client.post(f"/api/tribes/{tribe.id}/invitations", json={"invitee_id": JULIA})
        assert response.status_code == 409

    def test_only_admins_see_who_has_no_login(self, client, session, tribe, julia):
        session["user"] = {"sub": "admin"}
        members = {m["user_id"]: m for m in client.get(f"/api/tribes/{tribe.id}/members").json()}
        assert members[JULIA]["without_login"] is True
        assert members[JULIA]["display_name"] == "Julia"
        session["user"] = {"sub": JULIA}
        assert all("without_login" not in m for m in client.get(f"/api/tribes/{tribe.id}/members").json())

    def test_admin_of_another_tribe_cannot_invite(self, client, session, tribe, julia, db_session):
        other = _shared_tribe(db_session, admin_id="mallory", name="Other")
        session["user"] = {"sub": "mallory"}
        assert client.post(f"/api/tribes/{tribe.id}/invitations", json={"invitee_id": JULIA}).status_code == 404
        # Inviting the same address into the own Tribe never opens the profile without the invited mailbox.
        token = client.post(f"/api/tribes/{other.id}/invitations", json={"invitee_id": JULIA}).json()["token"]
        session.clear()
        client.get(f"/invite/{token}")
        assert "/invite/with/" not in client.get("/invite").text


@pytest.mark.unit
class TestAppleSignIn:
    def test_client_secret_is_signed_with_the_apple_key(self):
        from authlib.jose import jwt
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        from app.utils.apple_signin import apple_client_secret

        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        public = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        with (
            patch.object(settings, "social_auth_apple_client_id", "org.example.web"),
            patch.object(settings, "social_auth_apple_team_id", "TEAM"),
            patch.object(settings, "social_auth_apple_key_id", "KEY"),
            patch.object(settings, "social_auth_apple_private_key", pem.replace("\n", "\\n")),
        ):
            claims = jwt.decode(apple_client_secret(), public)
        assert claims["iss"] == "TEAM"
        assert claims["sub"] == "org.example.web"
        assert claims.header["kid"] == "KEY"

    def test_cross_site_answer_keeps_the_session_cookie(self):
        """Apple posts without our cookie: the answer must not set a new session, and must hand over the state."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from starlette.middleware.sessions import SessionMiddleware

        from app.auth import apple_callback_post
        from app.middleware.csrf import CSRFMiddleware

        app = FastAPI()
        app.add_api_route("/social-callback/apple", apple_callback_post, methods=["POST"])
        app.add_middleware(CSRFMiddleware, config=MagicMock(auth_enabled=True))
        app.add_middleware(SessionMiddleware, secret_key="s" * 40)
        response = TestClient(app).post(
            "/social-callback/apple", data={"code": "a&b", "state": "st", "user": "{}"}, follow_redirects=False
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/social-callback/apple?code=a%26b&state=st"
        assert "set-cookie" not in response.headers
