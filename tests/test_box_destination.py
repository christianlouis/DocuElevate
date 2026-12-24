"""Box as a destination: sign-in, the one grant that changes with every renewal, folders and uploads.

Box is faked at the HTTP level, so everything on our side is the real code.
"""

import base64
import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import UserIntegration
from app.utils import box_client
from app.utils.box_client import BoxClient, BoxError, BoxSignInError, access_token, bound_credentials
from app.utils.destination_health import classify_destination_error
from app.utils.encryption import decrypt_value, encrypt_value

SOON = timedelta(minutes=50)


def _answer(status: int, data: Any = None, headers: dict[str, str] | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(data or {}).encode()
    response.headers.update(headers or {})
    return response


class FakeBox:
    """Box accounts, one per refresh token family (the part before the dash)."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.current: dict[str, int] = {}  # account -> number of the only refresh token still accepted
        self.dead_access: set[str] = set()
        self.calls: list[str] = []
        self.sessions: dict[str, dict[str, Any]] = {}
        self.fail: dict[str, requests.Response] = {}
        self.commit_waits = 1
        self.page = 2

    def add(self, account: str, parent: str, name: str, kind: str = "folder", content: bytes = b"") -> str:
        item_id = str(len(self.items) + 100)
        self.items[item_id] = {
            "id": item_id,
            "account": account,
            "parent": parent,
            "name": name,
            "type": kind,
            "versions": [content],
        }
        return item_id

    def paths(self, account: str) -> dict[str, list[bytes]]:
        """Return every file of the account by path with its versions."""

        def path(item: dict[str, Any]) -> str:
            parent = self.items.get(item["parent"])
            return f"{path(parent) if parent else ''}/{item['name']}"

        return {path(i): i["versions"] for i in self.items.values() if i["type"] == "file" and i["account"] == account}

    def folder_names(self, account: str) -> list[str]:
        return [i["name"] for i in self.items.values() if i["type"] == "folder" and i["account"] == account]

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", url, **kwargs)

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        parts = urlsplit(url)
        self.calls.append(f"{method} {parts.hostname}{parts.path}")
        for piece, answer in self.fail.items():
            if piece in url:
                return answer
        if parts.path == "/oauth2/token":
            return self._token(kwargs["data"])
        token = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        account = token.split("-")[0]
        if token in self.dead_access or account not in self.current:
            return _answer(401)
        path = parts.path.removeprefix("/api").removeprefix("/2.0")
        if parts.hostname == "upload.box.com":
            return self._upload(method, path, account, kwargs)
        if method == "POST" and path == "/folders":
            return self._create(account, kwargs["json"])
        folder_id = path.split("/")[2]
        if folder_id != "0" and self.items[folder_id]["account"] != account:
            return _answer(404)
        entries = [i for i in self.items.values() if i["parent"] == folder_id and i["account"] == account]
        start = int(kwargs["params"].get("marker") or 0)
        data: dict[str, Any] = {"entries": entries[start : start + self.page]}
        data["entries"] = [{k: i[k] for k in ("id", "name", "type")} for i in data["entries"]]
        if start + self.page < len(entries):
            data["next_marker"] = str(start + self.page)
        return _answer(200, data)

    def _token(self, data: dict[str, Any]) -> requests.Response:
        if data["client_secret"] != "operator-secret":
            return _answer(401, {"error": "invalid_client"})
        if data["grant_type"] == "authorization_code":
            account = data["code"].removeprefix("code-of-")
            self.current[account] = self.current.get(account, 0) + 1
        else:
            account, number = data["refresh_token"].split("-")
            if self.current.get(account) != int(number):
                return _answer(400, {"error": "invalid_grant"})
            self.current[account] += 1
        number = self.current[account]
        return _answer(
            200, {"access_token": f"{account}-a{number}", "refresh_token": f"{account}-{number}", "expires_in": 3600}
        )

    def _taken(self, account: str, parent: str, name: str) -> dict[str, Any] | None:
        same = (i for i in self.items.values() if i["account"] == account and i["parent"] == parent)
        return next((i for i in same if i["name"].casefold() == name.casefold()), None)

    def _create(self, account: str, body: dict[str, Any]) -> requests.Response:
        taken = self._taken(account, body["parent"]["id"], body["name"])
        if taken:
            conflicts = [{"type": taken["type"], "id": taken["id"]}]
            return _answer(409, {"code": "item_name_in_use", "context_info": {"conflicts": conflicts}})
        return _answer(201, {"id": self.add(account, body["parent"]["id"], body["name"])})

    def _store(self, account: str, parent: str, name: str, file_id: str | None, content: bytes) -> requests.Response:
        if file_id is None:
            file_id = self.add(account, parent, name, "file", content)
        else:
            self.items[file_id]["versions"].append(content)
        return _answer(201, {"entries": [{"id": file_id}]})

    def _conflict(self, account: str, parent: str, name: str) -> requests.Response | None:
        taken = self._taken(account, parent, name)
        if taken is None:
            return None
        conflicts = {"type": taken["type"], "id": taken["id"]}
        return _answer(409, {"code": "item_name_in_use", "context_info": {"conflicts": conflicts}})

    def _upload(self, method: str, path: str, account: str, kwargs: dict[str, Any]) -> requests.Response:
        steps = path.strip("/").split("/")
        if steps[1] == "upload_sessions" and len(steps) > 2:
            return self._part(self.sessions[steps[2]], steps, kwargs)
        file_id = steps[1] if steps[1] not in ("content", "upload_sessions") else None
        if steps[-1] == "upload_sessions":
            body = kwargs["json"]
            conflict = None if file_id else self._conflict(account, body["folder_id"], body["file_name"])
            if conflict is not None:
                return conflict
            session_id = f"s{len(self.sessions)}"
            self.sessions[session_id] = {**body, "account": account, "file_id": file_id, "content": b"", "parts": []}
            return _answer(201, {"id": session_id, "part_size": 8})
        assert list(kwargs["files"]) == ["attributes", "file"], "Box needs the attributes first"
        attributes = json.loads(kwargs["files"]["attributes"][1])
        parent, name = attributes["parent"]["id"], attributes["name"]
        conflict = None if file_id else self._conflict(account, parent, name)
        if conflict is not None:  # an answer with an error status is falsy
            return conflict
        return self._store(account, parent, name, file_id, kwargs["files"]["file"][1])

    def _part(self, session: dict[str, Any], steps: list[str], kwargs: dict[str, Any]) -> requests.Response:
        digest = kwargs["headers"]["Digest"]
        if steps[-1] == "commit":
            assert digest == _sha(session["content"])
            assert kwargs["json"]["parts"] == session["parts"]
            assert len(session["content"]) == session["file_size"]
            if self.commit_waits:
                self.commit_waits -= 1
                return _answer(202, headers={"Retry-After": "0"})
            return self._store(
                session["account"],
                session.get("folder_id", ""),
                session.get("file_name", ""),
                session["file_id"],
                session["content"],
            )
        data, start = kwargs["data"], len(session["content"])
        assert digest == _sha(data)
        assert kwargs["headers"]["Content-Range"] == f"bytes {start}-{start + len(data) - 1}/{session['file_size']}"
        session["content"] += data
        session["parts"].append({"part_id": str(len(session["parts"]))})
        return _answer(200, {"part": session["parts"][-1]})


def _sha(content: bytes) -> str:
    return "sha=" + base64.b64encode(hashlib.sha1(content, usedforsecurity=False).digest()).decode()


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch, db_session: Any) -> FakeBox:
    """Box with the operator's app; our code opens its own database sessions on the test database."""
    fake = FakeBox()
    monkeypatch.setattr(requests, "request", fake.request)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(box_client.time, "sleep", lambda seconds: None)
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(settings, "box_client_id", "operator-app")
    monkeypatch.setattr(settings, "box_client_secret", "operator-secret")
    monkeypatch.setattr(settings, "public_base_url", "https://docs.example.org")
    return fake


@pytest.fixture
def as_user(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Switch the person who sends the next requests."""

    def switch(owner: str) -> None:
        for module in ("app.api.integrations", "app.views.integrations", "app.views.box", "app.views.storage_sign_in"):
            monkeypatch.setattr(f"{module}.get_current_owner_id", lambda request: owner)

    switch("alice")
    return switch


def connect(
    db: Any,
    box: FakeBox,
    account: str = "alice",
    folder: str = "/Post",
    valid_for: timedelta = -SOON,
    signed_in: bool = True,
    **more: Any,
) -> UserIntegration:
    """Store a Box destination, by default signed in and with an access token that has run out."""
    grant = None
    if signed_in:
        box.current[account] = 1
        expires = (datetime.now(timezone.utc) + valid_for).isoformat()
        grant = {"refresh_token": f"{account}-1", "access_token": f"{account}-a1", "expires_at": expires}
    row = UserIntegration(
        **{
            "owner_id": account,
            "direction": "DESTINATION",
            "integration_type": "BOX",
            "name": "My Box",
            "config": json.dumps({"folder_path": folder}),
            "credentials": encrypt_value(json.dumps({**grant, **more.pop("extra", {})})) if grant else None,
            "is_active": signed_in,
            **more,
        }
    )
    db.add(row)
    db.commit()
    return row


def grant_of(db: Any, row: UserIntegration) -> dict[str, Any]:
    db.refresh(row)
    return json.loads(decrypt_value(row.credentials))


def client_of(row: UserIntegration) -> BoxClient:
    return BoxClient(bound_credentials("BOX", row.id, {}))


def write(tmp_path: Path, content: bytes, name: str = "letter.pdf") -> str:
    path = tmp_path / name
    path.write_bytes(content)
    return str(path)


def renewals(box: FakeBox) -> int:
    return sum(call.endswith("/oauth2/token") for call in box.calls)


@pytest.mark.unit
class TestGrant:
    def test_a_valid_access_token_is_used_without_a_renewal(self, db_session, box):
        row = connect(db_session, box, valid_for=SOON)
        assert access_token(row.id) == "alice-a1"
        assert renewals(box) == 0

    def test_every_renewal_stores_the_new_refresh_token(self, db_session, box):
        row = connect(db_session, box)
        assert access_token(row.id) == "alice-a2"
        assert grant_of(db_session, row)["refresh_token"] == "alice-2"
        assert access_token(row.id, rejected="alice-a2") == "alice-a3"
        assert grant_of(db_session, row)["refresh_token"] == "alice-3"

    def test_a_token_used_by_another_worker_meanwhile_is_no_reason_to_give_up(self, db_session, box, monkeypatch):
        row = connect(db_session, box)
        real = box_client._ask_for_tokens

        def beaten(refresh_token: str) -> dict[str, Any] | None:
            monkeypatch.setattr(box_client, "_ask_for_tokens", real)
            assert access_token(row.id) == "alice-a2"  # the other worker is quicker
            return real(refresh_token)

        monkeypatch.setattr(box_client, "_ask_for_tokens", beaten)
        assert access_token(row.id) == "alice-a2"

    def test_a_withdrawn_sign_in_pauses_the_destination(self, db_session, box):
        row = connect(db_session, box)
        box.current["alice"] = 9
        with pytest.raises(BoxSignInError) as caught:
            access_token(row.id)
        assert caught.value.expired
        assert classify_destination_error(caught.value) == "auth"
        assert renewals(box) == 1

    def test_a_wrong_app_secret_is_the_operators_problem(self, db_session, box, monkeypatch):
        row = connect(db_session, box)
        monkeypatch.setattr(settings, "box_client_secret", "old-secret")
        with pytest.raises(BoxSignInError) as caught:
            access_token(row.id)
        assert not caught.value.expired
        assert classify_destination_error(caught.value) == "auth"
        assert grant_of(db_session, row)["refresh_token"] == "alice-1"

    def test_an_outage_keeps_the_grant(self, db_session, box):
        row = connect(db_session, box)
        box.fail["oauth2/token"] = _answer(503)
        with pytest.raises(BoxError) as caught:
            access_token(row.id)
        assert classify_destination_error(caught.value) == "unreachable"
        assert grant_of(db_session, row)["refresh_token"] == "alice-1"

    def test_the_row_decides_whose_box_is_used_not_the_stored_text(self, db_session, box):
        victim = connect(db_session, box, "bob", valid_for=SOON)
        row = connect(db_session, box, valid_for=SOON, extra={"integration_id": victim.id})
        assert bound_credentials("BOX", row.id, grant_of(db_session, row))["integration_id"] == row.id
        assert "integration_id" not in bound_credentials("S3", 5, {})

    def test_idle_sign_ins_are_renewed_before_box_ends_them(self, db_session, box):
        from app.tasks.box_sign_in import renew_box_sign_ins

        idle = connect(db_session, box, valid_for=-timedelta(days=31))
        used = connect(db_session, box, "bob", valid_for=-timedelta(days=2))
        gone = connect(db_session, box, "carol", valid_for=-timedelta(days=70))
        box.current["carol"] = 9
        assert renew_box_sign_ins() == {"renewed": 1, "failed": 1}
        assert grant_of(db_session, idle)["refresh_token"] == "alice-2"
        assert grant_of(db_session, used)["refresh_token"] == "bob-1"
        assert grant_of(db_session, gone)["refresh_token"] == "carol-1"

    def test_the_daily_task_is_scheduled_and_routed(self):
        from app.celery_app import celery

        name = "app.tasks.box_sign_in.renew_box_sign_ins"
        worker_source = (Path(__file__).resolve().parent.parent / "app" / "celery_worker.py").read_text("utf-8")
        assert f'"task": "{name}"' in worker_source
        assert "renew_box_sign_ins" in worker_source.split("beat_schedule")[0]
        assert celery.conf.task_routes[name]["queue"] == "upload_maintenance"


@pytest.mark.unit
class TestUpload:
    def test_missing_folders_are_created_and_existing_ones_used(self, db_session, box, tmp_path):
        row = connect(db_session, box)
        box.add("alice", "0", "post")  # Box does not tell upper and lower case apart
        client = client_of(row)
        path = write(tmp_path, b"one")
        client.upload(client.ensure_folder("/Post/2026"), path)
        assert box.paths("alice") == {"/post/2026/letter.pdf": [b"one"]}
        assert client.ensure_folder("") == "0"

    def test_the_same_name_becomes_a_new_version(self, db_session, box, tmp_path):
        client = client_of(connect(db_session, box))
        first = client.upload("0", write(tmp_path, b"one"))
        assert client.upload("0", write(tmp_path, b"two")) == first
        assert box.paths("alice") == {"/letter.pdf": [b"one", b"two"]}

    def test_large_files_go_in_parts(self, db_session, box, tmp_path, monkeypatch):
        monkeypatch.setattr(box_client, "CHUNKED_FROM", 10)
        client = client_of(connect(db_session, box))
        client.upload("0", write(tmp_path, b"0123456789abcdefghij"))
        client.upload("0", write(tmp_path, b"second version of it"))
        assert box.paths("alice") == {"/letter.pdf": [b"0123456789abcdefghij", b"second version of it"]}

    def test_an_access_token_withdrawn_early_is_renewed_once(self, db_session, box, tmp_path):
        client = client_of(connect(db_session, box, valid_for=SOON))
        box.dead_access.add("alice-a1")
        client.upload("0", write(tmp_path, b"one"))
        assert box.paths("alice") == {"/letter.pdf": [b"one"]}
        assert renewals(box) == 1

    @pytest.mark.parametrize(
        ("status", "code", "reason"),
        [
            (403, "storage_limit_exceeded", "quota"),
            (403, "file_size_limit_exceeded", None),
            (403, "access_denied_insufficient_permissions", "auth"),
            (503, "unavailable", "unreachable"),
        ],
    )
    def test_only_problems_of_the_account_pause_it(self, db_session, box, tmp_path, status, code, reason):
        client = client_of(connect(db_session, box))
        box.fail["files/content"] = _answer(status, {"code": code})
        with pytest.raises(BoxError) as caught:
            client.upload("0", write(tmp_path, b"one"))
        assert classify_destination_error(caught.value) == reason
        assert "alice-" not in str(caught.value)

    def test_dot_segments_are_refused(self, db_session, box):
        with pytest.raises(ValueError, match="Invalid"):
            client_of(connect(db_session, box)).ensure_folder("/Post/../other")

    def test_the_delivery_task_files_the_document(self, db_session, box, tmp_path, monkeypatch):
        from app.tasks import upload_to_user_integration as task

        victim = connect(db_session, box, "bob", valid_for=SOON)
        row = connect(db_session, box, folder="/Post/{Eingangsjahr}", extra={"integration_id": victim.id})
        monkeypatch.setattr(task, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
        with patch.object(task, "log_task_progress"):
            result = task.upload_to_user_integration.apply(args=[write(tmp_path, b"one"), row.id]).get()
        assert result["status"] == "Completed"
        assert result["web_url"].startswith("https://app.box.com/file/")
        year = str(datetime.now().year)
        assert box.paths("alice") == {f"/Post/{year}/letter.pdf": [b"one"]}
        assert box.paths("bob") == {}


@pytest.mark.integration
class TestSignIn:
    def start(self, client: Any, row: UserIntegration) -> dict[str, str]:
        answer = client.get(f"/box-setup?integration_id={row.id}", follow_redirects=False)
        assert answer.status_code == 303
        target = urlsplit(answer.headers["location"])
        assert f"{target.scheme}://{target.netloc}{target.path}" == "https://account.box.com/api/oauth2/authorize"
        return {key: values[0] for key, values in parse_qs(target.query).items()}

    def test_signing_in_stores_the_grant_and_switches_on(self, client, db_session, box, as_user):
        row = connect(db_session, box, signed_in=False)
        query = self.start(client, row)
        assert query["redirect_uri"] == "https://docs.example.org/box-callback"
        assert "secret" not in json.dumps(query)
        answer = client.get(f"/box-callback?code=code-of-alice&state={query['state']}", follow_redirects=False)
        assert (answer.status_code, answer.headers["location"]) == (303, f"/integrations/{row.id}/folder")
        assert grant_of(db_session, row)["refresh_token"] == "alice-1"
        assert row.is_active
        again = client.get(f"/box-callback?code=code-of-alice&state={query['state']}", follow_redirects=False)
        assert again.status_code == 400

    def test_a_new_sign_in_sends_what_waited(self, client, db_session, box, as_user):
        row = connect(db_session, box, paused_at=datetime.now(timezone.utc), paused_reason="auth")
        query = self.start(client, row)
        with patch("app.tasks.upload_to_user_integration._resume_after_probe") as resume:
            client.get(f"/box-callback?code=code-of-alice&state={query['state']}", follow_redirects=False)
        resume.assert_called_once_with(row.id, "BOX", "My Box")

    def test_a_foreign_state_is_refused(self, client, db_session, box, as_user):
        row = connect(db_session, box, signed_in=False)
        self.start(client, row)
        answer = client.get("/box-callback?code=code-of-mallory&state=guess", follow_redirects=False)
        assert answer.status_code == 400
        db_session.refresh(row)
        assert row.credentials is None

    def test_cancelling_changes_nothing(self, client, db_session, box, as_user):
        row = connect(db_session, box, signed_in=False)
        query = self.start(client, row)
        answer = client.get(f"/box-callback?error=access_denied&state={query['state']}")
        assert answer.status_code == 200
        assert "Box" in answer.text
        assert f"/box-setup?integration_id={row.id}" in answer.text
        assert renewals(box) == 0

    def test_a_refused_code_is_reported(self, client, db_session, box, as_user):
        row = connect(db_session, box, signed_in=False)
        query = self.start(client, row)
        box.fail["oauth2/token"] = _answer(400, {"error": "invalid_grant"})
        answer = client.get(f"/box-callback?code=code-of-alice&state={query['state']}")
        assert answer.status_code == 502
        db_session.refresh(row)
        assert row.credentials is None
        assert not row.is_active

    def test_nobody_reaches_the_connection_of_someone_else(self, client, db_session, box, as_user):
        row = connect(db_session, box, signed_in=False)
        query = self.start(client, row)
        as_user("bob")
        assert client.get(f"/box-setup?integration_id={row.id}", follow_redirects=False).status_code == 404
        answer = client.get(f"/box-callback?code=code-of-bob&state={query['state']}", follow_redirects=False)
        assert answer.status_code == 404
        db_session.refresh(row)
        assert row.credentials is None
        assert client.get(f"/api/integrations/{row.id}/folders").status_code == 404
        assert client.post(f"/api/integrations/{row.id}/test").status_code == 404

    def test_a_borrowed_account_cannot_be_replaced(self, client, db_session, box, as_user):
        row = connect(db_session, box, credentials_owner_id="lender")
        assert client.get(f"/box-setup?integration_id={row.id}", follow_redirects=False).status_code == 403

    def test_without_an_app_the_way_leads_back_not_in_a_circle(self, client, db_session, box, as_user, monkeypatch):
        row = connect(db_session, box, signed_in=False)
        monkeypatch.setattr(settings, "box_client_id", None)
        answer = client.get(f"/box-setup?integration_id={row.id}")
        assert answer.status_code == 503
        assert 'href="/integrations"' in answer.text
        assert "/box-setup" not in answer.text

    def test_visitors_of_the_demo_cannot_sign_in(self):
        from app.middleware.demo_guard import _denied

        assert _denied("GET", "/box-setup")
        assert _denied("GET", "/box-callback")


@pytest.mark.integration
class TestFoldersAndPages:
    def test_browse_create_and_choose(self, client, db_session, box, as_user):
        row = connect(db_session, box, folder="/Gone")
        for name in ("Archive", "Post", "Tax"):
            box.add("alice", "0", name)
        box.add("alice", "0", "note.pdf", "file")
        url = f"/api/integrations/{row.id}"
        top = client.get(f"{url}/folders")
        assert top.status_code == 200, top.text
        assert [folder["name"] for folder in top.json()["folders"]] == ["Archive", "Post", "Tax"]
        made = client.post(f"{url}/folders", json={"parent": "/post", "name": "2026"})
        assert made.status_code in (200, 201), made.text
        taken = client.post(f"{url}/folders", json={"parent": "/Post", "name": "2026"})
        assert taken.status_code >= 400
        chosen = client.put(f"{url}/folder", json={"folder": "/post/2026"})
        assert chosen.status_code == 200, chosen.text
        db_session.refresh(row)
        assert json.loads(row.config)["folder_path"] == "/Post/2026"
        for text in (top.text, made.text, chosen.text):
            assert "alice-a" not in text
        assert "Box" in client.get(f"/integrations/{row.id}/folder").text

    def test_an_ended_sign_in_leads_back_to_box(self, client, db_session, box, as_user):
        row = connect(db_session, box)
        box.current["alice"] = 9
        answer = client.get(f"/api/integrations/{row.id}/folders")
        assert answer.status_code >= 400
        assert "Box" in answer.text
        test = client.post(f"/api/integrations/{row.id}/test").json()
        assert not test["success"]
        assert "Box" in test["message"]

    def test_connection_test(self, client, db_session, box, as_user):
        row = connect(db_session, box, last_error="old")
        assert client.post(f"/api/integrations/{row.id}/test").json()["success"]
        db_session.refresh(row)
        assert row.last_error is None

    def test_folder_suggestion_reads_the_year_folders(self, db_session, box):
        from app.services.folder_structure import check

        row = connect(db_session, box)
        post = box.add("alice", "0", "Post")
        for year in ("2024", "2025", "2026"):
            box.add("alice", post, year)
        assert check(db_session, row).template == "/Post/{Eingangsjahr}"
        row.config = json.dumps({"folder_path": "/New"})
        db_session.commit()
        assert check(db_session, row).kind == "empty"

    def test_box_is_offered_once_the_operator_set_it_up(self, client, box, as_user, monkeypatch):
        from app.services.trial_journey import offered_storages

        assert "BOX_AVAILABLE = true" in client.get("/integrations").text
        assert "box" in [storage["id"] for storage in offered_storages()]
        monkeypatch.setattr(settings, "box_client_secret", None)
        assert "BOX_AVAILABLE = false" in client.get("/integrations").text
        assert "box" not in [storage["id"] for storage in offered_storages()]

    def test_a_source_cannot_use_box(self):
        from app.services.cloud_folders import folder_provider

        row = UserIntegration(integration_type="WATCH_FOLDER")
        assert folder_provider(row, {"source_type": "box"}) is None

    def test_where_do_my_documents_go(self):
        from app.services.document_places import describe_destination

        assert describe_destination("BOX", {"folder_path": "/Post/2026"})[0].startswith("Box")
