"""Tests for signing in to Microsoft (#1704) and Gmail (#1705) mailboxes with OAuth (XOAUTH2)."""

import base64
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models import SubscriptionPlan, UserImapAccount, UserProfile
from app.utils import mail_oauth
from app.utils.encryption import decrypt_value, encrypt_value

pytestmark = pytest.mark.usefixtures("public_hosts")

_OWNER = "alice@example.com"
_OTHER = "bob@example.com"
_TOKEN = "access-token-value"  # noqa: S105
_REFRESH = "refresh-token-value"  # noqa: S105


def _id_token(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def _response(status: int, payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload
    return resp


@pytest.fixture()
def configured(monkeypatch):
    """A Microsoft app registration (shared with OneDrive) is configured."""
    from app.config import settings

    monkeypatch.setattr(settings, "onedrive_client_id", "client-id")
    monkeypatch.setattr(settings, "onedrive_client_secret", "client-secret")
    monkeypatch.setattr(settings, "onedrive_tenant_id", "common")
    monkeypatch.setattr(settings, "public_base_url", "https://docs.example.com")


@pytest.fixture()
def fake_store(monkeypatch):
    """Replace the Redis transaction store with a dict that keeps single-use semantics."""
    store: dict[str, dict] = {}

    def put(state, transaction):
        store[state] = transaction

    def take(state):
        return store.pop(state, None)

    monkeypatch.setattr(mail_oauth, "store_transaction", put)
    monkeypatch.setattr(mail_oauth, "consume_transaction", take)
    return store


@pytest.fixture()
def engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng)
    yield eng
    Base.metadata.drop_all(bind=eng)


@pytest.fixture()
def session(engine):
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _plan(session, owner=_OWNER, max_mailboxes=2):
    session.add(UserProfile(user_id=owner, subscription_tier="starter"))
    if not session.query(SubscriptionPlan).filter_by(plan_id="starter").first():
        session.add(
            SubscriptionPlan(
                plan_id="starter",
                name="Starter",
                price_monthly=2.99,
                price_yearly=28.99,
                max_mailboxes=max_mailboxes,
                is_active=True,
            )
        )
    session.commit()


class _Client:
    """A TestClient whose authenticated owner can be switched between requests."""

    def __init__(self, engine):
        from app.api.imap_accounts import _get_owner_id
        from app.main import app

        self.owner = _OWNER
        self.app = app

        def override_db():
            s = sessionmaker(bind=engine)()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[_get_owner_id] = lambda: self.owner
        self.client = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)

    def close(self):
        self.client.close()
        self.app.dependency_overrides.clear()


@pytest.fixture()
def api(engine):
    c = _Client(engine)
    yield c
    c.close()


def _oauth_account(session, owner=_OWNER, *, expires_in=timedelta(hours=1), access=_TOKEN) -> UserImapAccount:
    acct = UserImapAccount(
        owner_id=owner,
        name="Outlook",
        host=mail_oauth.MICROSOFT_IMAP_HOST,
        port=993,
        username=f"{owner}",
        password=None,
        use_ssl=True,
        auth_type=mail_oauth.AUTH_MICROSOFT,
        oauth_access_token=encrypt_value(access),
        oauth_refresh_token=encrypt_value(_REFRESH),
        oauth_token_expires_at=datetime.now(timezone.utc) + expires_in,
    )
    session.add(acct)
    session.commit()
    session.refresh(acct)
    return acct


# ---------------------------------------------------------------------------
# Login helper and credential object
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestImapLogin:
    def test_password_uses_login(self):
        mail = MagicMock()
        mail_oauth.imap_login(mail, "user@example.com", "pw")
        mail.login.assert_called_once_with("user@example.com", "pw")
        mail.authenticate.assert_not_called()

    def test_token_uses_xoauth2(self):
        mail = MagicMock()
        mail_oauth.imap_login(mail, "user@example.com", mail_oauth.XOAuth2Credential(_TOKEN))
        mail.login.assert_not_called()
        mechanism, callback = mail.authenticate.call_args[0]
        assert mechanism == "XOAUTH2"
        assert callback(b"") == f"user=user@example.com\x01auth=Bearer {_TOKEN}\x01\x01".encode()

    def test_credential_never_prints_the_token(self):
        cred = mail_oauth.XOAuth2Credential(_TOKEN)
        assert _TOKEN not in str(cred)
        assert _TOKEN not in repr(cred)
        assert str(cred) != str(mail_oauth.XOAuth2Credential("another"))


# ---------------------------------------------------------------------------
# Token handling
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTokens:
    def test_cached_token_is_used_without_a_request(self, session, configured):
        acct = _oauth_account(session)
        with patch("app.utils.mail_oauth.requests.post") as post:
            cred = mail_oauth.access_credential(acct, session)
        post.assert_not_called()
        assert cred.access_token == _TOKEN

    def test_expired_token_is_refreshed_and_rotated_refresh_token_stored(self, session, configured):
        acct = _oauth_account(session, expires_in=timedelta(minutes=1))
        payload = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}
        with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, payload)) as post:
            cred = mail_oauth.access_credential(acct, session)
        assert cred.access_token == "new-access"
        sent = post.call_args.kwargs["data"]
        assert sent["grant_type"] == "refresh_token"
        assert sent["refresh_token"] == _REFRESH
        assert "IMAP.AccessAsUser.All" in sent["scope"]
        session.refresh(acct)
        assert acct.oauth_refresh_token.startswith("enc:")
        assert decrypt_value(acct.oauth_refresh_token) == "new-refresh"
        assert decrypt_value(acct.oauth_access_token) == "new-access"

    def test_revoked_grant_asks_for_new_sign_in(self, session, configured, caplog):
        acct = _oauth_account(session, expires_in=timedelta(minutes=-5))
        with patch(
            "app.utils.mail_oauth.requests.post",
            return_value=_response(400, {"error": "invalid_grant", "error_description": _REFRESH}),
        ):
            with pytest.raises(mail_oauth.MailOAuthError, match="Sign in to the mailbox again"):
                mail_oauth.access_credential(acct, session)
        assert _REFRESH not in caplog.text

    def test_exchange_reads_mailbox_address_from_id_token(self, configured):
        payload = {
            "access_token": _TOKEN,
            "refresh_token": _REFRESH,
            "expires_in": 3600,
            "id_token": _id_token({"preferred_username": "Alice@Outlook.com"}),
        }
        with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, payload)):
            tokens = mail_oauth.exchange_microsoft_code(code="c", redirect="https://x/cb")
        assert tokens["email"] == "Alice@Outlook.com"
        assert tokens["refresh_token"] == _REFRESH

    def test_password_account_secret_is_the_password(self, session):
        acct = UserImapAccount(
            owner_id=_OWNER, name="p", host="h", port=993, username="u", password=encrypt_value("pw")
        )
        assert mail_oauth.account_secret(acct) == "pw"


# ---------------------------------------------------------------------------
# API: start, callback, update, test
# ---------------------------------------------------------------------------


def _start(api, body=None):
    return api.client.post("/api/imap-accounts/oauth/microsoft/start", json=body or {"name": "Work"})


def _token_payload(email="alice@outlook.com"):
    return {
        "access_token": _TOKEN,
        "refresh_token": _REFRESH,
        "expires_in": 3600,
        "id_token": _id_token({"email": email}),
    }


@pytest.mark.integration
class TestOAuthApi:
    def test_status_reports_configuration(self, api, configured):
        resp = api.client.get("/api/imap-accounts/oauth/microsoft/status")
        assert resp.status_code == 200
        assert resp.json()["configured"] is True

    def test_start_without_configuration_is_refused(self, api, session, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "onedrive_client_id", None)
        _plan(session)
        assert _start(api).status_code == 400

    def test_start_respects_quota(self, api, session, configured, fake_store):
        session.add(UserProfile(user_id=_OWNER, subscription_tier="free"))
        session.commit()
        assert _start(api).status_code == 403
        assert fake_store == {}

    def test_full_sign_in_creates_an_encrypted_account(self, api, session, configured, fake_store):
        _plan(session)
        resp = _start(api)
        assert resp.status_code == 200
        url = resp.json()["authorize_url"]
        assert "IMAP.AccessAsUser.All" in url
        assert "docs.example.com%2Fapi%2Fimap-accounts%2Foauth%2Fmicrosoft%2Fcallback" in url
        (state,) = fake_store.keys()

        with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, _token_payload())):
            cb = api.client.get(
                "/api/imap-accounts/oauth/microsoft/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
        assert cb.status_code == 303
        assert cb.headers["location"].startswith("/imap-accounts?oauth=choose&choose=")

        acct = session.query(UserImapAccount).one()
        assert acct.owner_id == _OWNER
        assert acct.name == "Work"
        assert acct.username == "alice@outlook.com"
        assert acct.host == mail_oauth.MICROSOFT_IMAP_HOST
        assert acct.password is None
        assert acct.oauth_refresh_token.startswith("enc:")
        assert decrypt_value(acct.oauth_refresh_token) == _REFRESH

        listed = api.client.get("/api/imap-accounts/").json()
        assert listed[0]["auth_type"] == "oauth_microsoft"
        assert not any(_TOKEN in json.dumps(item) or _REFRESH in json.dumps(item) for item in listed)

    def test_state_is_single_use(self, api, session, configured, fake_store):
        _plan(session)
        _start(api)
        (state,) = fake_store.keys()
        with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, _token_payload())):
            api.client.get(
                "/api/imap-accounts/oauth/microsoft/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
            again = api.client.get(
                "/api/imap-accounts/oauth/microsoft/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
        assert again.headers["location"] == "/imap-accounts?oauth=invalid"
        assert session.query(UserImapAccount).count() == 1

    def test_second_user_cannot_finish_first_users_sign_in(self, api, session, configured, fake_store):
        _plan(session)
        _plan(session, owner=_OTHER)
        _start(api)
        (state,) = fake_store.keys()
        api.owner = _OTHER  # same browser session, but a different signed-in user
        with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, _token_payload())) as post:
            cb = api.client.get(
                "/api/imap-accounts/oauth/microsoft/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
        assert cb.headers["location"] == "/imap-accounts?oauth=invalid"
        post.assert_not_called()
        assert session.query(UserImapAccount).count() == 0

    def test_cancelled_sign_in_changes_nothing(self, api, session, configured, fake_store):
        _plan(session)
        _start(api)
        (state,) = fake_store.keys()
        cb = api.client.get(
            "/api/imap-accounts/oauth/microsoft/callback",
            params={"state": state, "error": "access_denied", "error_description": "<script>x</script>"},
            follow_redirects=False,
        )
        assert cb.headers["location"] == "/imap-accounts?oauth=cancelled"
        assert session.query(UserImapAccount).count() == 0

    def test_sign_in_again_must_use_the_same_mailbox(self, api, session, configured, fake_store):
        _plan(session)
        acct = _oauth_account(session)
        assert _start(api, {"account_id": acct.id}).status_code == 200
        (state,) = fake_store.keys()
        with patch(
            "app.utils.mail_oauth.requests.post",
            return_value=_response(200, _token_payload(email="someone-else@outlook.com")),
        ):
            cb = api.client.get(
                "/api/imap-accounts/oauth/microsoft/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
        assert cb.headers["location"] == "/imap-accounts?oauth=other_account"

    def test_sign_in_again_for_someone_elses_account_is_404(self, api, session, configured, fake_store):
        _plan(session)
        theirs = _oauth_account(session, owner=_OTHER)
        assert _start(api, {"account_id": theirs.id}).status_code == 404
        assert fake_store == {}

    def test_oauth_account_server_cannot_be_changed(self, api, session):
        acct = _oauth_account(session)
        resp = api.client.put(f"/api/imap-accounts/{acct.id}", json={"host": "imap.attacker.example"})
        assert resp.status_code == 422
        ok = api.client.put(f"/api/imap-accounts/{acct.id}", json={"name": "Renamed", "is_active": False})
        assert ok.status_code == 200
        assert ok.json()["name"] == "Renamed"

    def test_saved_account_test_uses_the_token(self, api, session, configured):
        acct = _oauth_account(session)
        with patch(
            "app.api.imap_accounts.test_imap_connection", return_value={"success": True, "message": "ok"}
        ) as tester:
            resp = api.client.post(f"/api/imap-accounts/{acct.id}/test")
        assert resp.json()["success"] is True
        secret = tester.call_args[0][3]
        assert isinstance(secret, mail_oauth.XOAuth2Credential)
        assert secret.access_token == _TOKEN


# ---------------------------------------------------------------------------
# Poller
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_poller_signs_in_oauth_accounts_with_the_token(session, engine, configured):
    from app.tasks import imap_tasks

    _oauth_account(session)
    with (
        patch.object(imap_tasks, "_get_db_session", side_effect=sessionmaker(bind=engine)),
        patch.object(imap_tasks, "_legacy_mailbox_has_owned_integration", return_value=False),
        patch.object(imap_tasks, "_resolve_categories_for_profile", return_value=["pdf"]),
        patch.object(imap_tasks, "record_poll_success"),
        patch.object(imap_tasks, "pull_inbox", return_value=True) as pull,
    ):
        imap_tasks._pull_user_imap_accounts()
    secret = pull.call_args.kwargs["password"]
    assert isinstance(secret, mail_oauth.XOAuth2Credential)
    assert secret.access_token == _TOKEN


@pytest.mark.unit
def test_poller_records_a_needed_sign_in(session, engine, configured):
    from app.tasks import imap_tasks

    acct = _oauth_account(session, expires_in=timedelta(minutes=-5))
    with (
        patch.object(imap_tasks, "_get_db_session", side_effect=sessionmaker(bind=engine)),
        patch.object(imap_tasks, "_legacy_mailbox_has_owned_integration", return_value=False),
        patch.object(imap_tasks, "_resolve_categories_for_profile", return_value=["pdf"]),
        patch.object(imap_tasks, "pull_inbox", return_value=True) as pull,
        patch("app.utils.mail_oauth.requests.post", return_value=_response(400, {"error": "invalid_grant"})),
    ):
        imap_tasks._pull_user_imap_accounts()
    pull.assert_not_called()
    session.refresh(acct)
    assert "Sign in to the mailbox again" in acct.last_error


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_page_shows_microsoft_mailbox_without_tokens(engine, session, configured, google_configured):
    from app.main import app

    _oauth_account(session)

    def override_db():
        s = sessionmaker(bind=engine)()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_db
    try:
        with (
            patch("app.views.imap_accounts.get_current_owner_id", return_value=_OWNER),
            patch("app.views.imap_accounts.get_user_tier_id", return_value="starter"),
            patch(
                "app.views.imap_accounts.get_tier",
                return_value={"id": "starter", "name": "Starter", "max_mailboxes": 3},
            ),
            TestClient(app, base_url="http://localhost") as client,
        ):
            resp = client.get("/imap-accounts")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert "Connect Microsoft mailbox" in resp.text
    assert "Connect Gmail" in resp.text
    assert "oauth_microsoft" in resp.text
    assert _TOKEN not in resp.text
    assert _REFRESH not in resp.text
    assert "enc:" not in resp.text


# ---------------------------------------------------------------------------
# Gmail (#1705)
# ---------------------------------------------------------------------------


@pytest.fixture()
def google_configured(monkeypatch):
    """The Google Drive OAuth client is configured (and reused for Gmail)."""
    from app.config import settings

    monkeypatch.setattr(settings, "google_drive_client_id", "g-client")
    monkeypatch.setattr(settings, "google_drive_client_secret", "g-secret")
    monkeypatch.setattr(settings, "public_base_url", "https://docs.example.com")


def _google_payload(email="alice@gmail.com", scope="https://mail.google.com/ openid email"):
    return {
        "access_token": _TOKEN,
        "refresh_token": _REFRESH,
        "expires_in": 3599,
        "scope": scope,
        "id_token": _id_token({"email": email, "email_verified": True}),
    }


def _start_google(api, body=None):
    return api.client.post("/api/imap-accounts/oauth/google/start", json=body or {"name": "Gmail"})


@pytest.mark.integration
class TestGmailOAuth:
    def test_hidden_without_google_client(self, api, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "google_drive_client_id", "")
        assert api.client.get("/api/imap-accounts/oauth/google/status").json()["configured"] is False
        assert _start_google(api).status_code == 400

    def test_unknown_provider_is_rejected(self, api, google_configured):
        assert api.client.post("/api/imap-accounts/oauth/yahoo/start", json={}).status_code == 422

    def test_full_gmail_sign_in(self, api, session, google_configured, fake_store):
        _plan(session)
        resp = _start_google(api)
        assert resp.status_code == 200
        url = resp.json()["authorize_url"]
        assert url.startswith(mail_oauth.GOOGLE_AUTHORIZE_URL)
        assert "https%3A%2F%2Fmail.google.com%2F" in url
        assert "access_type=offline" in url
        assert "consent" in url
        assert "%2Fapi%2Fimap-accounts%2Foauth%2Fgoogle%2Fcallback" in url
        (state,) = fake_store.keys()
        assert fake_store[state]["provider"] == "google"

        with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, _google_payload())) as post:
            cb = api.client.get(
                "/api/imap-accounts/oauth/google/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
        assert cb.headers["location"].startswith("/imap-accounts?oauth=choose&choose=")
        assert post.call_args.args[0] == mail_oauth.GOOGLE_TOKEN_URL
        acct = session.query(UserImapAccount).one()
        assert acct.auth_type == mail_oauth.AUTH_GOOGLE
        assert acct.host == "imap.gmail.com"
        assert acct.username == "alice@gmail.com"
        assert decrypt_value(acct.oauth_access_token) == _TOKEN

    def test_microsoft_state_cannot_finish_a_google_callback(
        self, api, session, configured, google_configured, fake_store
    ):
        _plan(session)
        _start(api)
        (state,) = fake_store.keys()
        with patch("app.utils.mail_oauth.requests.post") as post:
            cb = api.client.get(
                "/api/imap-accounts/oauth/google/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
        assert cb.headers["location"] == "/imap-accounts?oauth=invalid"
        post.assert_not_called()
        assert session.query(UserImapAccount).count() == 0

    def test_missing_mail_scope_is_refused(self, api, session, google_configured, fake_store):
        _plan(session)
        _start_google(api)
        (state,) = fake_store.keys()
        payload = _google_payload(scope="openid email")
        with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, payload)):
            cb = api.client.get(
                "/api/imap-accounts/oauth/google/callback",
                params={"state": state, "code": "abc"},
                follow_redirects=False,
            )
        assert cb.headers["location"] == "/imap-accounts?oauth=failed"
        assert session.query(UserImapAccount).count() == 0

    def test_second_user_cannot_sign_in_first_users_gmail_again(self, api, session, google_configured, fake_store):
        acct = _oauth_account(session)
        acct.auth_type = mail_oauth.AUTH_GOOGLE
        session.commit()
        api.owner = _OTHER
        assert _start_google(api, {"account_id": acct.id}).status_code == 404
        assert fake_store == {}


@pytest.mark.unit
def test_gmail_token_refresh_uses_google_endpoint(session, google_configured):
    acct = _oauth_account(session, expires_in=timedelta(minutes=-1))
    acct.auth_type = mail_oauth.AUTH_GOOGLE
    session.commit()
    payload = {"access_token": "fresh", "expires_in": 3599}
    with patch("app.utils.mail_oauth.requests.post", return_value=_response(200, payload)) as post:
        cred = mail_oauth.access_credential(acct, session)
    assert cred.access_token == "fresh"
    assert post.call_args.args[0] == mail_oauth.GOOGLE_TOKEN_URL
    assert post.call_args.kwargs["data"]["grant_type"] == "refresh_token"
    # Google keeps the refresh token; the stored one must survive a refresh without rotation.
    assert decrypt_value(acct.oauth_refresh_token) == _REFRESH


@pytest.mark.unit
def test_gmail_revoked_grant_message_names_google(session, google_configured):
    acct = _oauth_account(session, expires_in=timedelta(minutes=-1))
    acct.auth_type = mail_oauth.AUTH_GOOGLE
    session.commit()
    with patch("app.utils.mail_oauth.requests.post", return_value=_response(400, {"error": "invalid_grant"})):
        with pytest.raises(mail_oauth.MailOAuthError, match="Google sign-in has expired"):
            mail_oauth.access_credential(acct, session)
