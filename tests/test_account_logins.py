"""Connect further sign-ins to the own account, disconnect them, and repeated provider answers."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from authlib.integrations.base_client.errors import MismatchingStateError
from starlette.requests import Request
from starlette.responses import RedirectResponse

from app.config import settings
from app.models import ApiToken, AuditLog, FileRecord, LocalUser, LoginIdentity, ProviderGrant, UserProfile, UserSession
from app.services import login_links
from app.services.tribe_invitations import signed_in_as_profile
from app.utils.session_manager import create_session
from app.views.account_nav import build_account_area_nav

PROVIDERS = {
    "google": {"name": "Google", "icon": "fab fa-google", "color": "red"},
    "apple": {"name": "Apple", "icon": "fab fa-apple", "color": "gray"},
}
OWNER = "a" * 64
CHRIS = {"sub": OWNER, "preferred_username": "chris", "email": "chris@example.com", "name": "Chris", "is_admin": True}
EVE = {"sub": "eve", "preferred_username": "eve", "email": "eve@example.com", "name": "Eve"}


class FakeProvider:
    """An OAuth client that keeps its state in the session like Authlib and uses it up once."""

    def __init__(self) -> None:
        self.count = 0
        self.extra: dict = {}
        self.person: dict = {}

    async def authorize_redirect(self, request, redirect_uri, **extra):
        self.count += 1
        self.extra = extra
        request.session[f"_state_{self.count}"] = True
        return RedirectResponse(f"https://provider.example/auth?client_id=x&state=s{self.count}", status_code=302)

    async def authorize_access_token(self, request):
        if not request.session.pop(f"_state_{request.query_params.get('state', '')[1:]}", None):
            raise MismatchingStateError()
        return {"userinfo": self.person, "refresh_token": "grant"}


@pytest.fixture
def session():
    """One browser session shared by all requests of a test, with sign-in switched on."""
    data: dict = {"user": dict(CHRIS)}
    with (
        patch("starlette.requests.Request.session", new_callable=lambda: property(lambda self: data)),
        patch.object(settings, "auth_enabled", True),
        patch.object(settings, "session_secret", "s" * 40),
        patch("app.auth.get_current_user", side_effect=lambda request: data.get("user")),
        patch("app.auth.SOCIAL_PROVIDERS", PROVIDERS),
        # The callback routes exist only when the app starts with sign-in switched on.
        patch("starlette.requests.Request.url_for", return_value="https://docs.example.com/social-callback/x"),
        patch("app.auth.apple_client_secret", return_value="x"),
        patch("app.utils.notification.notify_user_signup"),
    ):
        yield data


@pytest.fixture
def provider(session):
    fake = FakeProvider()
    with patch("app.auth.oauth") as oauth:
        oauth.google = oauth.apple = fake
        yield fake


@pytest.fixture(autouse=True)
def profiles(db_session):
    db_session.add_all(
        [
            UserProfile(user_id=OWNER, display_name="Chris", onboarding_completed=True),
            UserProfile(user_id="eve", display_name="Eve", onboarding_completed=True),
        ]
    )
    db_session.commit()


def _start(client, provider_key: str = "google") -> str:
    """Press "Connect" and return the state of the sign-in it started."""
    response = client.post(f"/account/logins/connect/{provider_key}", follow_redirects=False)
    assert response.status_code == 303
    return response.headers["location"].rsplit("state=", 1)[1]


def _answer(db, session, provider, state: str, sub: str, key: str = "google", email: str = "private@gmail.example"):
    """Run the callback as the browser does after the person chose the account *sub* at the provider."""
    from app.auth import social_callback

    provider.person = {"sub": sub, "email": email, "name": "C"}
    request = MagicMock(spec=Request)
    request.session = session
    request.query_params = {"state": state}
    request.headers = {}
    request.cookies = {}
    request.client = None
    return asyncio.run(social_callback(request, key, db=db)).headers["location"]


def _identities(db) -> list[tuple[str, str, str]]:
    return [(row.provider, row.subject, row.owner_id) for row in db.query(LoginIdentity).order_by(LoginIdentity.id)]


@pytest.mark.integration
class TestConnect:
    def test_google_opens_the_own_account_afterwards(self, client, session, provider, db_session):
        state = _start(client)
        assert provider.extra == {"prompt": "select_account"}
        assert _answer(db_session, session, provider, state, "g-1") == "/account/logins?result=connected"

        assert _identities(db_session) == [("google", "g-1", OWNER)]
        assert session["user"] == CHRIS, "connecting must not sign in anew"
        page = client.get("/account/logins?result=connected").text
        assert "From now on this sign-in opens your account" in page
        assert "/disconnect" in page

        # Signed out, then in with Google: the same account, with the names its data is stored under.
        session.clear()
        asyncio.run(_normal_start(provider, session))
        assert _answer(db_session, session, provider, "s2", "g-1") == "/upload"
        assert session["user"]["sub"] == OWNER
        assert session["user"]["preferred_username"] == "chris"
        assert session["user"]["is_admin"] is False
        assert db_session.query(UserProfile).filter_by(user_id="g-1").count() == 0

        events = {row.action: row for row in db_session.query(AuditLog).all()}
        assert "private@gmail.example" not in str([(row.user, row.details) for row in events.values()])
        assert "g-1" not in str(events["login_connected"].details)
        assert "login" in events

    def test_empty_account_from_an_earlier_try_is_no_obstacle(self, client, session, provider, db_session):
        db_session.add_all(
            [
                UserProfile(user_id="g-1"),
                ApiToken(owner_id="g-1", name="App", token_hash="h", token_prefix="de_"),
            ]
        )
        create_session(db_session, "g-1")
        assert _answer(db_session, session, provider, _start(client), "g-1").endswith("=connected")
        assert db_session.query(UserSession).filter_by(user_id="g-1", is_revoked=False).count() == 0
        assert db_session.query(ApiToken).filter_by(owner_id="g-1", is_active=True).count() == 0
        assert db_session.query(UserProfile).filter_by(user_id="g-1").count() == 1, "nothing is deleted"

    def test_two_google_accounts(self, client, session, provider, db_session):
        for sub in ("g-1", "g-2"):
            assert _answer(db_session, session, provider, _start(client), sub).endswith("=connected")
        assert len(_identities(db_session)) == 2
        assert _answer(db_session, session, provider, _start(client), "g-2").endswith("=already")

    def test_apple_keeps_the_grant_and_allows_one(self, client, session, provider, db_session):
        with patch("app.utils.encryption.encrypt_value", return_value="enc:x"):
            assert _answer(db_session, session, provider, _start(client, "apple"), "a-1", "apple").endswith("connected")
            assert _answer(db_session, session, provider, _start(client, "apple"), "a-2", "apple").endswith("one_apple")
        assert db_session.query(ProviderGrant).one().owner_id == OWNER

    def test_mail_goes_to_the_account_not_to_the_new_address(self, db_session):
        with (
            patch.object(settings, "email_host", "smtp.example.com"),
            patch("app.database.SessionLocal", return_value=db_session),
            patch("app.utils.local_auth._smtp_send") as send,
        ):
            login_links.notify_changed(CHRIS, OWNER, "Google", connected=True, locale="de")
            login_links.notify_changed(
                {**CHRIS, "email": "x@gmail.example", "login_email": "x@gmail.example"},
                OWNER,
                "Google",
                connected=False,
                locale="de",
            )
        subject, html_body, plain_body, address = send.call_args_list[0].args
        assert address == "chris@example.com"
        assert subject == "Google öffnet jetzt dein DocuElevate-Konto"
        assert "/account/logins" in html_body and "/account/logins" in plain_body
        assert send.call_count == 1


async def _normal_start(provider, session) -> None:
    from app.auth import social_login

    request = MagicMock(spec=Request)
    request.session = session
    await social_login(request, "google")


@pytest.mark.integration
class TestTakeover:
    """Nobody may get into, or lose, an account through this page."""

    def test_sign_in_of_another_account_is_refused(self, client, session, provider, db_session):
        db_session.add(LoginIdentity(provider="google", subject="g-eve", owner_id="eve"))
        db_session.commit()
        assert _answer(db_session, session, provider, _start(client), "g-eve").endswith("=other_account")
        assert _identities(db_session) == [("google", "g-eve", "eve")]

    def test_account_with_documents_is_refused(self, client, session, provider, db_session):
        db_session.add(FileRecord(owner_id="g-9", filehash="h", local_filename="/x", file_size=1))
        db_session.commit()
        assert _answer(db_session, session, provider, _start(client), "g-9").endswith("=has_data")
        assert _identities(db_session) == []

    @pytest.mark.parametrize("values", [{"is_blocked": True}, {"stripe_customer_id": "cus_1"}])
    def test_blocked_or_paying_account_is_refused(self, client, session, provider, db_session, values):
        db_session.add(UserProfile(user_id="g-9", **values))
        db_session.commit()
        _answer(db_session, session, provider, _start(client), "g-9")
        assert _identities(db_session) == []

    def test_other_person_signed_in_meanwhile(self, client, session, provider, db_session):
        state = _start(client)
        session["user"] = dict(EVE)
        assert _answer(db_session, session, provider, state, "g-1").endswith("=expired")
        assert _identities(db_session) == []
        assert session["user"] == EVE

    def test_signed_out_meanwhile_does_not_sign_in(self, client, session, provider, db_session):
        state = _start(client)
        session.pop("user")
        assert _answer(db_session, session, provider, state, "g-1").endswith("=expired")
        assert "user" not in session
        assert _identities(db_session) == []

    def test_too_late(self, client, session, provider, db_session):
        state = _start(client)
        session[login_links.SESSION_KEY]["at"] = int(time.time()) - login_links.MAX_AGE - 5
        assert _answer(db_session, session, provider, state, "g-1").endswith("=expired")
        assert _identities(db_session) == []

    def test_abandoned_request_does_not_connect_a_later_normal_sign_in(self, client, session, provider, db_session):
        _start(client)
        asyncio.run(_normal_start(provider, session))
        _answer(db_session, session, provider, "s2", "g-1")
        assert _identities(db_session) == []
        assert session["user"]["sub"] == "g-1"

    def test_answer_with_a_foreign_state_connects_nothing(self, client, session, provider, db_session):
        _start(client)
        _answer(db_session, session, provider, "s99", "g-attacker")
        assert _identities(db_session) == []
        assert session["user"] == CHRIS

    def test_emergency_session_cannot_connect(self, client, session, provider, db_session):
        session["user"]["auth_method"] = "emergency"
        response = client.post("/account/logins/connect/google", follow_redirects=False)
        assert response.headers["location"].endswith("=emergency")
        assert provider.count == 0

    def test_connecting_needs_a_post(self, client, session, provider):
        assert client.get("/account/logins/connect/google", follow_redirects=False).status_code in (404, 405)
        assert provider.count == 0


@pytest.mark.integration
class TestDisconnect:
    @pytest.fixture
    def login(self, db_session) -> int:
        row = LoginIdentity(provider="google", subject="g-1", owner_id=OWNER)
        db_session.add(row)
        db_session.commit()
        return row.id

    def _press(self, client, login_id: int) -> str:
        response = client.post(f"/account/logins/{login_id}/disconnect", follow_redirects=False)
        assert response.status_code == 303
        return response.headers["location"].rsplit("=", 1)[1]

    def test_disconnect_ends_the_other_browsers(self, client, session, db_session, login):
        current = create_session(db_session, OWNER)
        other = create_session(db_session, OWNER)
        session["_session_token"] = current.session_token
        assert self._press(client, login) == "disconnected"
        assert _identities(db_session) == []
        db_session.expire_all()
        assert (current.is_revoked, other.is_revoked) == (False, True)
        assert signed_in_as_profile(db_session, {"sub": "g-1"}, "google") == {"sub": "g-1"}

    def test_foreign_login_stays(self, client, session, db_session, login):
        session["user"] = dict(EVE)
        assert self._press(client, login) == "failed"
        assert len(_identities(db_session)) == 1
        assert f"/{login}/disconnect" not in client.get("/account/logins").text

    def test_last_way_in_stays(self, client, session, db_session, login):
        session["user"]["login_email"] = "private@gmail.example"
        assert self._press(client, login) == "last_login"
        # A sign-in whose provider is switched off is no way in either.
        db_session.add(LoginIdentity(provider="github", subject="1", owner_id=OWNER))
        db_session.commit()
        assert self._press(client, login) == "last_login"
        db_session.add(LoginIdentity(provider="google", subject="g-2", owner_id=OWNER))
        db_session.commit()
        assert self._press(client, login) == "disconnected"

    def test_password_is_another_way_in(self, client, session, db_session):
        db_session.add_all(
            [
                LocalUser(email="eve@example.com", username="eve", hashed_password="x", is_active=True),
                LoginIdentity(provider="google", subject="g-3", owner_id="eve@example.com"),
            ]
        )
        db_session.commit()
        session["user"] = {"sub": "eve@example.com", "login_email": "e@gmail.example"}
        assert self._press(client, db_session.query(LoginIdentity).one().id) == "disconnected"


@pytest.mark.integration
class TestRepeatedAnswer:
    def test_second_request_continues_to_the_page(self, client, session, provider, db_session):
        state = _start(client)
        first = _answer(db_session, session, provider, state, "g-1")
        assert _answer(db_session, session, provider, state, "g-1") == first == "/account/logins?result=connected"

    def test_second_request_with_the_old_cookie(self, client, session, provider, db_session):
        state = _start(client)
        before = {**session}
        _answer(db_session, session, provider, state, "g-1")
        before.pop("_state_1")  # The provider accepts a code only once.
        assert _answer(db_session, before, provider, state, "g-1").endswith("=connected")

    def test_cancelled_at_the_provider(self, client, session, provider, db_session):
        state = _start(client)
        provider.authorize_access_token = AsyncMock(side_effect=RuntimeError("access_denied"))
        assert _answer(db_session, session, provider, state, "g-1").endswith("=failed")

    def test_normal_sign_in_twice(self, session, provider, db_session):
        session.clear()
        asyncio.run(_normal_start(provider, session))
        first = _answer(db_session, session, provider, "s1", "g-1")
        user = session["user"]
        assert _answer(db_session, session, provider, "s1", "g-other") == first
        assert session["user"] == user, "a repeated answer must not change who is signed in"

    def test_unknown_state_without_a_session_is_still_an_error(self, session, provider, db_session):
        session.clear()
        assert _answer(db_session, session, provider, "s1", "g-1").startswith("/login?error=")

    def test_sso_callback_twice(self, session):
        from app.auth import oauth_callback

        request = MagicMock(spec=Request)
        request.session = session
        session["signed_in_target"] = "/files"
        with patch("app.auth.oauth") as oauth:
            oauth.authentik.authorize_access_token = AsyncMock(side_effect=MismatchingStateError())
            assert asyncio.run(oauth_callback(request, db=MagicMock())).headers["location"] == "/files"
            session.clear()
            assert "/login?error" in asyncio.run(oauth_callback(request, db=MagicMock())).headers["location"]


@pytest.mark.integration
def test_page_needs_a_provider(client, session):
    keys = {item["key"] for group in build_account_area_nav() for item in group["items"]}
    assert "logins" in keys
    page = client.get("/account/logins").text
    assert 'href="/account/logins"' in page and 'aria-current="page"' in page
    assert "Connect Google" in page and "administrator rights" in page
    with patch("app.auth.SOCIAL_PROVIDERS", {}):
        assert "logins" not in {item["key"] for group in build_account_area_nav() for item in group["items"]}
        assert client.get("/account/logins", follow_redirects=False).headers["location"] == "/account/profile"


@pytest.mark.integration
class TestAccountOpenedByTheProvider:
    """A person who signs in with Google first gets a new account, and the page has to say so."""

    HINT = "Looking for your documents?"

    def test_empty_account_names_its_sign_in_and_the_way_to_the_other_account(self, client, session):
        session["user"] = {**EVE, "auth_provider": "google"}
        page = client.get("/account/logins?result=already").text
        assert "You opened this account with this sign-in" in page
        assert self.HINT in page and 'href="/logout"' in page
        assert "No sign-in is connected yet" not in page and "/disconnect" not in page

    def test_no_hint_once_the_account_holds_documents(self, client, session, db_session):
        db_session.add(
            FileRecord(owner_id="eve", filehash="h", original_filename="a.pdf", local_filename="a.pdf", file_size=1)
        )
        db_session.commit()
        session["user"] = {**EVE, "auth_provider": "google"}
        page = client.get("/account/logins").text
        assert "You opened this account with this sign-in" in page and self.HINT not in page

    @pytest.mark.parametrize("extra", [{}, {"auth_provider": "google", "login_email": "private@gmail.example"}])
    def test_other_sign_ins_are_not_named_as_the_own_one(self, client, session, extra):
        session["user"] = {**CHRIS, **extra}
        page = client.get("/account/logins").text
        assert "You opened this account with this sign-in" not in page and self.HINT not in page
