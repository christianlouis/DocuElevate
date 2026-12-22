"""The Dropbox sign-in keeps app secret and refresh token on the server (#1729)."""

import json
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

from app.config import settings
from app.models import UserIntegration
from app.utils import oauth_transactions
from app.utils.encryption import decrypt_value

TEMPLATES = Path(__file__).parents[1] / "frontend" / "templates"
TOKENS = {"refresh_token": "new-refresh", "access_token": "short-lived"}
OWN_APP = {"app_key": "own-key", "app_secret": "own-secret"}


class _FakeRedis:
    """Just enough Redis for one transaction."""

    def __init__(self):
        self.data = {}

    def set(self, key, value, ex, nx):
        assert ex <= 600 and nx
        self.data[key] = value
        return True

    def eval(self, _script, _count, key):
        return self.data.pop(key, None)


@pytest.fixture
def store(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(oauth_transactions, "_client", lambda provider: fake)
    return fake


@pytest.fixture
def exchange():
    with patch("app.api.dropbox.exchange_oauth_token", return_value=dict(TOKENS)) as mock:
        yield mock


@pytest.fixture
def as_user(monkeypatch):
    """Switch the person who sends the next requests."""

    def switch(owner):
        monkeypatch.setattr("app.api.dropbox.get_current_owner_id", lambda request: owner)

    switch("alice")
    return switch


def _integration(db, owner="alice"):
    row = UserIntegration(
        owner_id=owner, direction="DESTINATION", integration_type="DROPBOX", name="Dropbox", config="{}"
    )
    db.add(row)
    db.commit()
    return row


def _start(client, **fields):
    response = client.post("/api/dropbox/auth-start", data=fields)
    assert response.status_code == 200, response.text
    query = parse_qs(urlparse(response.json()["authorize_url"]).query)
    return response, query["state"][0]


def _finish(client, state):
    return client.post("/api/dropbox/exchange-token", data={"code": "abc", "state": state})


@pytest.mark.security
class TestDropboxSignIn:
    def test_personal_sign_in_saves_on_the_server(self, client, db_session, store, exchange, as_user):
        row = _integration(db_session)
        started, state = _start(client, integration_id=row.id, **OWN_APP)
        assert "own-secret" not in started.text
        assert "own-secret" not in str(store.data)  # encrypted at rest

        finished = _finish(client, state)
        assert finished.json() == {"status": "success", "integration_id": row.id, "access_token": "short-lived"}
        assert exchange.call_args.kwargs["payload"]["client_secret"] == "own-secret"
        db_session.refresh(row)
        assert json.loads(decrypt_value(row.credentials)) == {**OWN_APP, "refresh_token": "new-refresh"}

    def test_operator_app_secret_is_not_copied(self, client, db_session, store, exchange, as_user, monkeypatch):
        monkeypatch.setattr(settings, "dropbox_allow_global_credentials_for_integrations", True)
        monkeypatch.setattr(settings, "dropbox_app_key", "operator-key")
        monkeypatch.setattr(settings, "dropbox_app_secret", "operator-secret")
        row = _integration(db_session)
        _, state = _start(client, integration_id=row.id)
        assert _finish(client, state).status_code == 200
        db_session.refresh(row)
        assert json.loads(decrypt_value(row.credentials)) == {
            "refresh_token": "new-refresh",
            "use_global_app_secret": True,
        }

    def test_operator_app_must_be_allowed(self, client, db_session, store, as_user, monkeypatch):
        monkeypatch.setattr(settings, "dropbox_allow_global_credentials_for_integrations", False)
        monkeypatch.setattr(settings, "dropbox_app_key", "operator-key")
        monkeypatch.setattr(settings, "dropbox_app_secret", "operator-secret")
        row = _integration(db_session)
        assert client.post("/api/dropbox/auth-start", data={"integration_id": row.id}).status_code == 400

    def test_global_sign_in_saves_the_settings(self, client, store, exchange, monkeypatch):
        monkeypatch.setattr(settings, "dropbox_app_key", "stored-key")
        monkeypatch.setattr(settings, "dropbox_app_secret", "stored-secret")
        monkeypatch.setattr(settings, "dropbox_refresh_token", "old")
        monkeypatch.setattr(settings, "dropbox_folder", "/old")
        _, state = _start(client, app_key="stored-key", folder_path="/Scans")
        with patch("app.api.dropbox.save_setting_to_db", return_value=True) as save:
            finished = _finish(client, state)
        assert finished.json() == {"status": "success", "integration_id": None}
        assert {call.args[1]: call.args[2] for call in save.call_args_list} == {
            "dropbox_refresh_token": "new-refresh",
            "dropbox_app_key": "stored-key",
            "dropbox_app_secret": "stored-secret",
            "dropbox_folder": "/Scans",
        }

    def test_stored_secret_is_not_used_for_another_app(self, client, store, monkeypatch):
        monkeypatch.setattr(settings, "dropbox_app_key", "stored-key")
        monkeypatch.setattr(settings, "dropbox_app_secret", "stored-secret")
        assert client.post("/api/dropbox/auth-start", data={"app_key": "other-key"}).status_code == 400

    def test_wrong_state_is_rejected(self, client, db_session, store, exchange, as_user):
        row = _integration(db_session)
        _start(client, integration_id=row.id, **OWN_APP)
        assert _finish(client, "forged").status_code == 400
        exchange.assert_not_called()

    def test_state_works_only_once(self, client, db_session, store, exchange, as_user):
        row = _integration(db_session)
        _, state = _start(client, integration_id=row.id, **OWN_APP)
        exchange.side_effect = RuntimeError("Dropbox is down")
        with pytest.raises(RuntimeError):
            _finish(client, state)
        exchange.side_effect = None
        exchange.reset_mock()
        assert _finish(client, state).status_code == 400
        exchange.assert_not_called()

    def test_second_user_cannot_finish_or_start(self, client, db_session, store, exchange, as_user):
        row = _integration(db_session)
        _, state = _start(client, integration_id=row.id, **OWN_APP)
        as_user("bob")
        assert _finish(client, state).status_code == 400
        assert client.post("/api/dropbox/auth-start", data={"integration_id": row.id, **OWN_APP}).status_code == 404
        exchange.assert_not_called()


@pytest.mark.security
class TestNothingSecretInTheBrowser:
    def test_admin_page_shows_only_whether_values_exist(self, client, monkeypatch):
        monkeypatch.setattr(settings, "dropbox_app_key", "stored-key")
        monkeypatch.setattr(settings, "dropbox_app_secret", "stored-secret")
        monkeypatch.setattr(settings, "dropbox_refresh_token", "stored-refresh")
        page = client.get("/dropbox-setup").text
        assert "stored-secret" not in page
        assert "stored-refresh" not in page
        assert "Already saved. Leave empty to keep it." in page

    @pytest.mark.parametrize("name", ["dropbox.html", "dropbox_callback.html"])
    def test_pages_use_no_browser_storage(self, name):
        source = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "sessionStorage" not in source
        assert "localStorage" not in source

    def test_callback_code_cannot_break_out_of_the_script(self, client):
        page = client.get("/dropbox-callback", params={"code": "</script><script>alert(1)</script>", "state": "s"}).text
        assert "<script>alert(1)" not in page
