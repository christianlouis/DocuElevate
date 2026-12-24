"""One folder picker for connected Dropbox, Google Drive and OneDrive accounts (#1040).

The providers are faked at the HTTP level, so sign-in, listing, creating, saving and the worker's scan use the real
code. No token may reach the browser.
"""

import json
from collections.abc import Callable
from typing import Any
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import pytest
import requests

from app.config import settings
from app.models import UserIntegration
from app.utils.encryption import decrypt_value, encrypt_value
from tests.cloud_accounts import CloudAccounts

PROVIDERS = ("dropbox", "google_drive", "onedrive")


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> CloudAccounts:
    """The three accounts, with the operator's apps configured."""
    accounts = CloudAccounts()
    monkeypatch.setattr(requests, "request", accounts.request)
    monkeypatch.setattr(requests, "post", lambda url, **kwargs: accounts.request("POST", url, **kwargs))
    monkeypatch.setattr(requests, "get", lambda url, **kwargs: accounts.request("GET", url, **kwargs))
    monkeypatch.setattr(settings, "dropbox_allow_global_credentials_for_integrations", True)
    for provider in ("dropbox_app_key", "google_drive_client_id", "onedrive_client_id"):
        monkeypatch.setattr(settings, provider, "operator-app")
    for provider in ("dropbox_app_secret", "google_drive_client_secret", "onedrive_client_secret"):
        monkeypatch.setattr(settings, provider, "operator-secret")
    return accounts


@pytest.fixture
def as_user(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Switch the person who sends the next requests."""

    def switch(owner: str) -> None:
        monkeypatch.setattr("app.api.integrations.get_current_owner_id", lambda request: owner)
        monkeypatch.setattr("app.views.integrations.get_current_owner_id", lambda request: owner)

    switch("alice")
    return switch


def grant(provider: str, **more: Any) -> dict[str, Any]:
    """Return what the sign-in stores for *provider*."""
    base: dict[str, Any] = {"refresh_token": f"{provider}-grant"}
    if provider != "google_drive":
        base["use_global_app_secret"] = True
    return {**base, **more}


def connect(db: Any, provider: str, source: bool = True, config: dict | None = None, **more: Any) -> UserIntegration:
    """Store an integration of Alice that is already signed in."""
    row = UserIntegration(
        owner_id="alice",
        direction="SOURCE" if source else "DESTINATION",
        integration_type="WATCH_FOLDER" if source else provider.upper(),
        name="Mine",
        config=json.dumps({**({"source_type": provider} if source else {}), **(config or {})}),
        credentials=encrypt_value(json.dumps(grant(provider, **more))),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def names(answer: Any) -> list[str]:
    assert answer.status_code == 200, answer.text
    return [folder["name"] for folder in answer.json()["folders"]]


def config_of(db: Any, row: UserIntegration) -> dict[str, Any]:
    db.refresh(row)
    return json.loads(row.config)


@pytest.mark.integration
@pytest.mark.parametrize("provider", PROVIDERS)
class TestSameContractForEveryProvider:
    def test_browse_down_and_choose_a_source_folder(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        url = f"/api/integrations/{row.id}"
        top = client.get(f"{url}/folders")
        assert names(top) == ["Archive", "Post & Papers"]
        assert top.json()["trail"] == [] and top.json()["path"] == "/"

        ref = top.json()["folders"][1]["ref"]
        inner = client.get(f"{url}/folders", params={"folder": ref})
        assert names(inner) == ["2026"]
        year = client.get(f"{url}/folders", params={"folder": inner.json()["folders"][0]["ref"]}).json()
        assert year["path"] == "/Post & Papers/2026"
        assert [step["name"] for step in year["trail"]] == ["Post & Papers", "2026"]
        assert year["folders"] == []

        saved = client.put(f"{url}/folder", json={"folder": year["ref"]})
        assert saved.status_code == 200, saved.text
        config = config_of(db_session, row)
        assert config["source_type"] == provider
        assert config["folder_path"] == "/Post & Papers/2026"
        if provider == "google_drive":
            assert config["folder_id"] == year["ref"] != config["folder_path"]
        # Coming back opens the chosen folder.
        assert client.get(f"{url}/folders").json()["path"] == "/Post & Papers/2026"

    def test_destination_uses_the_key_the_delivery_reads(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider, source=False, config={"agent_sidecar": True}, scope=cloud.FULL)
        url = f"/api/integrations/{row.id}"
        ref = client.get(f"{url}/folders").json()["folders"][0]["ref"]
        assert client.put(f"{url}/folder", json={"folder": ref}).status_code == 200
        config = config_of(db_session, row)
        key = {"dropbox": "folder", "google_drive": "folder_id", "onedrive": "folder_path"}[provider]
        assert config[key] == ref
        assert config["agent_sidecar"] is True

    def test_new_folder_is_created_once(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider, source=False, scope=cloud.FULL)
        url = f"/api/integrations/{row.id}/folders"
        parent = client.get(url).json()["folders"][0]["ref"]
        made = client.post(url, json={"parent": parent, "name": " Taxes "})
        assert made.status_code == 201, made.text
        assert made.json()["name"] == "Taxes"
        assert client.get(url, params={"folder": made.json()["ref"]}).json()["path"] == "/Archive/Taxes"
        again = client.post(url, json={"parent": parent, "name": "Taxes"})
        assert again.status_code == 409
        assert again.json()["detail"]["code"] == "name_taken"
        assert cloud.names(provider).count("Taxes") == 1

    @pytest.mark.parametrize("name", [" ", ".", "..", "a/b", "a\\b", "a\nb"])
    def test_unusable_names_never_reach_the_provider(self, client, db_session, cloud, as_user, provider, name):
        row = connect(db_session, provider, source=False, scope=cloud.FULL)
        before = cloud.names(provider)
        answer = client.post(f"/api/integrations/{row.id}/folders", json={"parent": "", "name": name})
        assert answer.status_code == 422
        assert cloud.names(provider) == before

    def test_withdrawn_sign_in_asks_to_sign_in_again(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        cloud.revoked.add(provider)
        answer = client.get(f"/api/integrations/{row.id}/folders")
        assert answer.status_code == 409
        assert answer.json()["detail"]["code"] == "expired"
        assert "Sign in again" in answer.json()["detail"]["message"]

    def test_wrong_operator_app_does_not_blame_the_person(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        cloud.app_rejected = True
        answer = client.get(f"/api/integrations/{row.id}/folders")
        assert (answer.status_code, answer.json()["detail"]["code"]) == (503, "app")

    def test_unreachable_provider(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        cloud.down = True
        answer = client.get(f"/api/integrations/{row.id}/folders")
        assert (answer.status_code, answer.json()["detail"]["code"]) == (502, "unreachable")

    def test_not_signed_in(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        row.credentials = None
        db_session.commit()
        answer = client.get(f"/api/integrations/{row.id}/folders")
        assert (answer.status_code, answer.json()["detail"]["code"]) == (409, "not_connected")

    def test_missing_folder_is_never_saved(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        before = row.config
        for ref in ("/Nowhere", "nowhere-id", "/../other", "/letter.pdf"):
            assert client.put(f"/api/integrations/{row.id}/folder", json={"folder": ref}).status_code == 404
        db_session.refresh(row)
        assert row.config == before

    def test_saved_folder_that_is_gone_or_a_pattern_opens_the_top(self, client, db_session, cloud, as_user, provider):
        for folder in ("/Gone", "/{Eingangsjahr}ff"):
            row = connect(
                db_session,
                provider,
                source=False,
                config={"folder": folder, "folder_path": folder, "folder_id": folder},
            )
            assert client.get(f"/api/integrations/{row.id}/folders").json()["path"] == "/"

    def test_no_token_or_secret_reaches_the_browser(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        pages = [
            client.get(f"/integrations/{row.id}/folder"),
            client.get(f"/api/integrations/{row.id}/folders"),
            client.put(f"/api/integrations/{row.id}/folder", json={"folder": ""}),
        ]
        for page in pages:
            assert page.status_code == 200, page.text
            for secret in (f"{provider}-grant", f"{provider}-access", "operator-secret"):
                assert secret not in page.text

    @pytest.mark.security
    def test_someone_else_can_do_nothing(self, client, db_session, cloud, as_user, provider):
        row = connect(db_session, provider)
        before = row.config
        as_user("mallory")
        url = f"/api/integrations/{row.id}"
        assert client.get(f"{url}/folders").status_code == 404
        assert client.post(f"{url}/folders", json={"name": "x"}).status_code == 404
        assert client.put(f"{url}/folder", json={"folder": ""}).status_code == 404
        assert client.get(f"/integrations/{row.id}/folder").status_code == 404
        assert cloud.calls == []
        db_session.refresh(row)
        assert row.config == before

    @pytest.mark.security
    def test_borrowed_account_is_not_opened(self, client, db_session, cloud, as_user, provider):
        """The member of a Tribe uses the admin's account (#1596) but may not look around in it."""
        row = connect(db_session, provider, source=False)
        row.credentials_owner_id = "tribe-admin"
        db_session.commit()
        url = f"/api/integrations/{row.id}"
        assert client.get(f"{url}/folders").status_code == 403
        assert client.post(f"{url}/folders", json={"name": "x"}).status_code == 403
        assert client.put(f"{url}/folder", json={"folder": ""}).status_code == 403
        assert cloud.calls == []


@pytest.mark.integration
class TestProviderDetails:
    def test_long_lists_are_read_page_by_page(self, client, db_session, cloud, as_user):
        for provider in PROVIDERS:
            for number in range(7):
                cloud.add(provider, f"/Archive/{number}")
            row = connect(db_session, provider)
            ref = client.get(f"/api/integrations/{row.id}/folders").json()["folders"][0]["ref"]
            answer = client.get(f"/api/integrations/{row.id}/folders", params={"folder": ref})
            assert names(answer) == [str(number) for number in range(7)]
            assert answer.json()["truncated"] is False

    def test_endless_lists_are_cut_and_say_so(self, client, db_session, cloud, as_user, monkeypatch):
        monkeypatch.setattr("app.services.cloud_folders._MAX_PAGES", 1)
        for provider in PROVIDERS:
            for number in range(7):
                cloud.add(provider, f"/{number}")
            row = connect(db_session, provider)
            assert client.get(f"/api/integrations/{row.id}/folders").json()["truncated"] is True

    def test_google_source_may_only_read(self, client, db_session, cloud, as_user):
        row = connect(db_session, "google_drive", scope=cloud.READONLY)
        assert client.get(f"/api/integrations/{row.id}/folders").json()["can_create"] is False
        answer = client.post(f"/api/integrations/{row.id}/folders", json={"name": "x"})
        assert (answer.status_code, answer.json()["detail"]["code"]) == (403, "read_only")

    def test_google_destination_sees_only_its_own_folders(self, client, db_session, cloud, as_user):
        """The narrow Google scope shows nothing of the person's drive until DocuElevate creates a folder."""
        cloud.narrow = True
        row = connect(db_session, "google_drive", source=False, scope=cloud.OWN_FILES)
        url = f"/api/integrations/{row.id}/folders"
        top = client.get(url).json()
        assert top["folders"] == [] and top["own_folders_only"] and top["can_create"]
        made = client.post(url, json={"name": "DocuElevate"}).json()
        inner = client.post(url, json={"parent": made["ref"], "name": "2026"}).json()
        assert names(client.get(url)) == ["DocuElevate"]
        assert client.get(url, params={"folder": inner["ref"]}).json()["path"] == "/DocuElevate/2026"

    def test_google_top_level(self, client, db_session, cloud, as_user):
        source = connect(db_session, "google_drive", scope=cloud.READONLY)
        target = connect(db_session, "google_drive", source=False, scope=cloud.OWN_FILES)
        for row, folder_id in ((source, "root"), (target, "")):
            assert client.put(f"/api/integrations/{row.id}/folder", json={"folder": ""}).status_code == 200
            assert config_of(db_session, row)["folder_id"] == folder_id

    def test_onedrive_keeps_the_renewed_grant_and_tenant(self, client, db_session, cloud, as_user):
        """Microsoft ends a refresh token after 90 days, so the new one has to be stored."""
        row = connect(db_session, "onedrive", tenant_id="tenant-a")
        cloud.renewed["onedrive"] = "onedrive-grant-2"
        assert client.get(f"/api/integrations/{row.id}/folders").status_code == 200
        db_session.refresh(row)
        stored = json.loads(decrypt_value(row.credentials))
        assert stored == {"use_global_app_secret": True, "tenant_id": "tenant-a", "refresh_token": "onedrive-grant-2"}
        assert "/tenant-a/oauth2/" in cloud.calls[0][1]

    def test_new_dropbox_folder_starts_the_true_up(self, client, db_session, cloud, as_user):
        row = connect(db_session, "dropbox", config={"folder_path": "/Archive", "true_up_existing": True})
        with patch("app.tasks.dropbox_corpus_import.queue_dropbox_watch_sync", return_value={}) as queue:
            answer = client.put(f"/api/integrations/{row.id}/folder", json={"folder": "/Post & Papers"})
        assert answer.status_code == 200
        assert queue.call_args.kwargs["replaced_root"] == "/Archive"

    def test_other_integrations_have_no_folder_page(self, client, db_session, cloud, as_user):
        row = connect(db_session, "dropbox")
        row.config = json.dumps({"source_type": "local"})
        db_session.commit()
        assert client.get(f"/integrations/{row.id}/folder").status_code == 404
        answer = client.get(f"/api/integrations/{row.id}/folders")
        assert (answer.status_code, answer.json()["detail"]["code"]) == (400, "unsupported")


@pytest.mark.unit
class TestWorker:
    """The worker uses the folder and the grant from the database, so nothing has to be restarted."""

    @pytest.fixture(autouse=True)
    def _worker(self, tmp_path, monkeypatch, db_session):
        self.enqueued: list[str] = []
        monkeypatch.setattr(settings, "workdir", str(tmp_path))
        monkeypatch.setattr(
            "app.tasks.watch_folder_tasks._enqueue_file",
            lambda path, filename, **kwargs: self.enqueued.append(filename),
        )
        monkeypatch.setattr("app.database.SessionLocal", lambda: db_session)
        monkeypatch.setattr(db_session, "close", lambda: None)

    @pytest.mark.parametrize(
        ("folder", "found"), [("/Post & Papers/2026", ["january.pdf"]), ("/", ["letter.pdf"])], ids=["folder", "top"]
    )
    def test_onedrive_scan_reads_the_chosen_folder(self, client, db_session, cloud, as_user, folder, found):
        from app.tasks.watch_folder_tasks import _scan_user_onedrive_folder

        row = connect(db_session, "onedrive", tenant_id="tenant-a")
        ref = "" if folder == "/" else folder
        assert client.put(f"/api/integrations/{row.id}/folder", json={"folder": ref}).status_code == 200
        cloud.renewed["onedrive"] = "onedrive-grant-2"
        cloud.calls.clear()
        creds = json.loads(decrypt_value(row.credentials))
        count = _scan_user_onedrive_folder(config_of(db_session, row), creds, {}, False, "alice", row.id)
        assert (count, self.enqueued) == (1, found)
        assert "/tenant-a/oauth2/" in cloud.calls[0][1]
        assert unquote(urlsplit(cloud.calls[1][1]).path).endswith(f"{folder}:/children" if ref else "root/children")
        db_session.refresh(row)
        assert json.loads(decrypt_value(row.credentials))["refresh_token"] == "onedrive-grant-2"

    def test_a_new_sign_in_is_not_overwritten_by_an_old_renewal(self, db_session):
        from app.utils.onedrive_credentials import keep_renewed_token

        row = connect(db_session, "onedrive")
        keep_renewed_token(row.id, "some-older-grant", "late-answer")
        db_session.refresh(row)
        assert json.loads(decrypt_value(row.credentials))["refresh_token"] == "onedrive-grant"

    def test_delivery_to_the_top_of_onedrive(self, db_session, tmp_path):
        from app.tasks.upload_to_user_integration import _upload_onedrive

        file = tmp_path / "a.pdf"
        file.write_bytes(b"%PDF")
        row = connect(db_session, "onedrive", source=False, tenant_id="tenant-a")
        with (
            patch("msal.ConfidentialClientApplication") as app,
            patch("requests.post") as post,
            patch("requests.put") as put,
            patch.object(settings, "onedrive_client_id", "operator-app"),
            patch.object(settings, "onedrive_client_secret", "operator-secret"),
        ):
            app.return_value.acquire_token_by_refresh_token.return_value = {"access_token": "a", "refresh_token": "new"}
            put.return_value.status_code = 201
            put.return_value.json.return_value = {}
            _upload_onedrive(
                str(file), {"folder_path": "/"}, grant("onedrive", tenant_id="tenant-a"), "t", integration_id=row.id
            )
        assert post.call_args.args[0].endswith("/me/drive/root:/a.pdf:/createUploadSession")
        assert app.call_args.kwargs["client_credential"] == "operator-secret"
        assert app.call_args.kwargs["authority"].endswith("/tenant-a")
        db_session.refresh(row)
        assert json.loads(decrypt_value(row.credentials))["refresh_token"] == "new"
