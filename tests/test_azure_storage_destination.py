"""Azure Storage as a destination. The SDK runs for real; only its HTTP transport is replaced."""

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

import pytest
import requests
from sqlalchemy.orm import sessionmaker

from app.models import UserIntegration
from app.utils import azure_storage
from app.utils.azure_storage import AzureStorageError, check_connection, check_names, parse_access, upload_file
from app.utils.borrowed_credentials import changed_location_keys
from app.utils.destination_health import classify_destination_error
from app.utils.encryption import decrypt_value, encrypt_value

KEY = base64.b64encode(b"k" * 64).decode()
SAS = "sv=2025-01-05&sr=c&sp=cwl&se=2999-01-01T00:00:00Z&sig=abc%2Bdef%3D"
CONFIG = {"account_name": "familypost", "container": "documents", "folder_prefix": "/Post/"}


class FakeAzure:
    """One container behind ``requests.Session.request``, which the SDK uses."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.types: dict[str, str] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.refuse: tuple[int, str] | None = None
        self.down = False

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        headers = {key.lower(): value for key, value in kwargs["headers"].items()}
        self.requests.append((method, url, headers))
        if self.down:
            raise requests.ConnectionError("name does not resolve")
        parts = urlsplit(url)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        if self.refuse:
            status, code = self.refuse
            body = f"<?xml version='1.0'?><Error><Code>{code}</Code><Message>{url}</Message></Error>"
            return self._answer(method, url, status, body, {"x-ms-error-code": code})
        if method == "PUT":
            name = unquote(parts.path).split("/", 2)[2]
            data = kwargs["data"]
            self.blobs[name] = data if isinstance(data, bytes) else data.read()
            self.types[name] = headers["x-ms-blob-content-type"]
            now = "Thu, 24 Dec 2026 20:00:00 GMT"
            return self._answer(method, url, 201, "", {"etag": '"1"', "last-modified": now})
        return self._answer(method, url, 200, self._list(query))

    def _list(self, query: dict[str, str]) -> str:
        prefix = query.get("prefix", "")
        below = [name[len(prefix) :] for name in self.blobs if name.startswith(prefix)]
        folders = sorted({name.split("/")[0] for name in below if "/" in name})
        rows = "".join(f"<BlobPrefix><Name>{escape(prefix + name)}/</Name></BlobPrefix>" for name in folders)
        return f"<?xml version='1.0'?><EnumerationResults><Blobs>{rows}</Blobs><NextMarker/></EnumerationResults>"

    @staticmethod
    def _answer(method: str, url: str, status: int, body: str, headers: dict[str, str] | None = None) -> Any:
        import io

        from urllib3 import HTTPResponse

        response = requests.Response()
        response.status_code = status
        response.headers.update({"content-type": "application/xml", **(headers or {})})
        response.raw = HTTPResponse(io.BytesIO(body.encode()), status=status, preload_content=False)
        response.url = url
        response.reason = str(status)
        response.request = requests.Request(method, url).prepare()
        return response


@pytest.fixture
def azure(monkeypatch: pytest.MonkeyPatch) -> FakeAzure:
    fake = FakeAzure()
    monkeypatch.setattr(requests.Session, "request", fake.request)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    return fake


@pytest.fixture
def alice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.api.integrations.get_current_owner_id", lambda request: "alice")


def write(tmp_path: Path, content: bytes = b"%PDF-1") -> str:
    path = tmp_path / "letter.pdf"
    path.write_bytes(content)
    return str(path)


def save(db: Any, credentials: dict[str, str] | None = None, **more: Any) -> UserIntegration:
    row = UserIntegration(
        **{
            "owner_id": "alice",
            "direction": "DESTINATION",
            "integration_type": "AZURE_STORAGE",
            "name": "Azure",
            "config": json.dumps(CONFIG),
            "credentials": encrypt_value(json.dumps(credentials or {"access_key": SAS})),
            "is_active": True,
            **more,
        }
    )
    db.add(row)
    db.commit()
    return row


@pytest.mark.unit
class TestSettings:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (KEY, ("key", KEY)),
            (f" {KEY}\n", ("key", KEY)),
            (
                f"DefaultEndpointsProtocol=https;AccountName=a;AccountKey={KEY};EndpointSuffix=core.windows.net",
                ("key", KEY),
            ),
            (SAS, ("sas", SAS)),
            (f"?{SAS}", ("sas", SAS)),
            (f"https://familypost.blob.core.windows.net/documents?{SAS}", ("sas", SAS)),
            (f"BlobEndpoint=https://a.blob.core.windows.net/;SharedAccessSignature={SAS}", ("sas", SAS)),
        ],
    )
    def test_everything_the_portal_offers_to_copy_works(self, value, expected):
        assert parse_access(value) == expected

    @pytest.mark.parametrize("value", [None, "", "my password", "abc"])
    def test_other_text_is_refused(self, value):
        with pytest.raises(AzureStorageError) as caught:
            parse_access(value)
        assert caught.value.code == "access"

    @pytest.mark.parametrize("account", ["", "ab", "Family", "evil.example.org/x", "a@b", "x" * 25])
    def test_the_account_can_never_name_another_host(self, account):
        with pytest.raises(AzureStorageError) as caught:
            check_names({**CONFIG, "account_name": account})
        assert caught.value.code == "account"

    @pytest.mark.parametrize("container", ["", "ab", "Documents", "a--b", "-abc", "abc-", "a/b", "../x", "x" * 64])
    def test_container_names(self, container):
        with pytest.raises(AzureStorageError) as caught:
            check_names({**CONFIG, "container": container})
        assert caught.value.code == "container"

    def test_a_borrower_cannot_move_the_destination_to_another_account(self):
        assert changed_location_keys(CONFIG, {**CONFIG, "account_name": "other"}) == ["account_name"]


@pytest.mark.unit
class TestRequests:
    def test_upload_with_a_signature(self, azure, tmp_path):
        assert upload_file(write(tmp_path), CONFIG, {"access_key": SAS}) == "Post/letter.pdf"
        assert azure.blobs == {"Post/letter.pdf": b"%PDF-1"}
        assert azure.types == {"Post/letter.pdf": "application/pdf"}
        method, url, headers = azure.requests[-1]
        assert url.startswith("https://familypost.blob.core.windows.net/documents/Post/letter.pdf?")
        assert "sig=" in url
        assert "if-none-match" not in headers  # an earlier file of that name is replaced

    def test_upload_with_a_key_signs_and_never_sends_it(self, azure, tmp_path):
        upload_file(write(tmp_path), {**CONFIG, "folder_prefix": ""}, {"access_key": KEY})
        assert list(azure.blobs) == ["letter.pdf"]
        _, url, headers = azure.requests[-1]
        assert headers["authorization"].startswith("SharedKey familypost:")
        assert KEY not in json.dumps([url, headers])

    @pytest.mark.parametrize(
        ("status", "code", "kind", "reason"),
        [
            (403, "AuthenticationFailed", "refused", "auth"),
            (403, "AuthorizationPermissionMismatch", "no_right", "auth"),
            (404, "ContainerNotFound", "no_container", None),
            (503, "ServerBusy", "failed", "unreachable"),
        ],
    )
    def test_refusals_are_short_and_classified(self, azure, tmp_path, status, code, kind, reason):
        azure.refuse = (status, code)
        with pytest.raises(AzureStorageError) as caught:
            upload_file(write(tmp_path), CONFIG, {"access_key": SAS})
        assert caught.value.code == kind
        assert classify_destination_error(caught.value) == reason
        assert "sig" not in str(caught.value)

    def test_an_unknown_account_is_unreachable(self, azure, tmp_path):
        azure.down = True
        with pytest.raises(AzureStorageError) as caught:
            upload_file(write(tmp_path), CONFIG, {"access_key": SAS})
        assert classify_destination_error(caught.value) == "unreachable"

    def test_an_ended_signature_pauses_without_a_request(self, azure, tmp_path):
        ended = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with pytest.raises(AzureStorageError) as caught:
            upload_file(write(tmp_path), CONFIG, {"access_key": SAS.replace("2999-01-01T00:00:00Z", ended)})
        assert caught.value.code == "sas_expired"
        assert classify_destination_error(caught.value) == "auth"
        assert azure.requests == []

    def test_connection_check_writes_nothing(self, azure):
        assert check_connection(CONFIG, {"access_key": SAS}) == "ok"
        azure.refuse = (403, "AuthorizationPermissionMismatch")
        assert check_connection(CONFIG, {"access_key": SAS}) == "ok_no_list"
        with pytest.raises(AzureStorageError) as caught:
            check_connection(CONFIG, {"access_key": SAS.replace("sp=cwl", "sp=rl")})
        assert caught.value.code == "no_write"
        assert {method for method, _, _ in azure.requests} == {"GET"}
        assert azure.blobs == {}

    def test_folder_names(self, azure):
        azure.blobs = {"Post/2025/a.pdf": b"", "Post/2026/b.pdf": b"", "Post/c.pdf": b"", "Other/x/d.pdf": b""}
        assert azure_storage.folder_names(CONFIG, {"access_key": SAS}) == ["2025", "2026"]


@pytest.mark.integration
class TestApi:
    BODY = {"direction": "DESTINATION", "integration_type": "AZURE_STORAGE", "name": "Azure"}

    def test_create_keeps_the_access_data_secret(self, client, db_session, alice):
        body = {**self.BODY, "config": CONFIG, "credentials": {"access_key": SAS}}
        answer = client.post("/api/integrations/", json=body)
        assert answer.status_code == 201, answer.text
        assert "sig=" not in answer.text
        row = db_session.query(UserIntegration).one()
        assert "sig=" not in row.credentials
        assert json.loads(decrypt_value(row.credentials)) == {"access_key": SAS}

    @pytest.mark.parametrize(
        ("config", "key"),
        [
            ({**CONFIG, "account_name": "https://evil.example.org"}, KEY),
            ({**CONFIG, "container": "No"}, KEY),
            (CONFIG, "not a key"),
            (None, KEY),
        ],
    )
    def test_wrong_settings_are_refused_when_saved(self, client, db_session, alice, config, key):
        body = {**self.BODY, "config": config, "credentials": {"access_key": key}}
        assert client.post("/api/integrations/", json=body).status_code == 422
        assert db_session.query(UserIntegration).count() == 0

    def test_update_checks_the_same(self, client, db_session, alice):
        row = save(db_session)
        url = f"/api/integrations/{row.id}"
        assert client.put(url, json={"config": {**CONFIG, "account_name": "a.b"}}).status_code == 422
        assert client.put(url, json={"credentials": {"access_key": "x y"}}).status_code == 422
        assert client.put(url, json={"name": "New"}).status_code == 200

    def test_test_button(self, client, db_session, alice, azure):
        row = save(db_session)
        assert client.post(f"/api/integrations/{row.id}/test").json()["success"]
        azure.refuse = (404, "ContainerNotFound")
        body = {"integration_type": "AZURE_STORAGE", "config": CONFIG, "credentials": {"access_key": KEY}}
        answer = client.post("/api/integrations/test", json=body).json()
        assert not answer["success"]
        assert "azure_storage." not in answer["message"]

    def test_stored_access_goes_only_to_its_own_account_and_owner(self, client, db_session, alice, azure, monkeypatch):
        row = save(db_session)
        body = {"integration_type": "AZURE_STORAGE", "integration_id": row.id, "config": CONFIG}
        assert client.post("/api/integrations/test", json=body).json()["success"]
        sent = len(azure.requests)
        other = client.post("/api/integrations/test", json={**body, "config": {**CONFIG, "account_name": "other"}})
        assert other.json()["code"] == "save_first"
        monkeypatch.setattr("app.api.integrations.get_current_owner_id", lambda request: "bob")
        assert client.post("/api/integrations/test", json=body).status_code == 404
        assert client.post(f"/api/integrations/{row.id}/test").status_code == 404
        assert len(azure.requests) == sent

    def test_borrowed_access_is_not_used_for_a_form_test(self, client, db_session, alice, azure):
        row = save(db_session, credentials_owner_id="lender")
        body = {"integration_type": "AZURE_STORAGE", "integration_id": row.id, "config": CONFIG}
        assert client.post("/api/integrations/test", json=body).status_code == 403

    def test_the_delivery_task_files_the_document(self, db_session, azure, tmp_path, monkeypatch):
        from app.tasks import upload_to_user_integration as task

        row = save(db_session)
        monkeypatch.setattr(task, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
        with patch.object(task, "log_task_progress"):
            result = task.upload_to_user_integration.apply(args=[write(tmp_path), row.id]).get()
        assert result == {"status": "Completed", "azure_blob": "Post/letter.pdf"}
        assert azure.blobs == {"Post/letter.pdf": b"%PDF-1"}

    def test_where_do_my_documents_go(self):
        from app.services.document_places import describe_destination

        label, url = describe_destination("AZURE_STORAGE", CONFIG)
        assert "documents" in label
        assert "Post" in label
        assert url is None
