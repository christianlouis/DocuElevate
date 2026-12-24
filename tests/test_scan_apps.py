"""Inboxes for scan apps and scanners (#1737): connections, WebDAV and the Paperless-compatible interface."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from defusedxml import ElementTree
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from app.api.api_tokens import hash_token
from app.config import settings
from app.middleware.csrf import CSRFMiddleware
from app.middleware.request_size_limit import RequestSizeLimitMiddleware
from app.middleware.scan_app_auth import ScanAppAuthMiddleware, is_scan_app_path
from app.models import ApiToken, DocumentIntake, FileRecord, ProcessingLog
from app.services import scan_apps
from app.utils.token_scopes import SCOPES, token_allows

pytestmark = pytest.mark.integration

PDF = b"%PDF-1.4\n%%EOF"
UPLOAD = "/paperless/api/documents/post_document/"


@pytest.fixture
def queued(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[dict]:
    """Multi-user installation with sign-in; returns what was queued for processing."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "scan_app_intake_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", "https://docs.example.com")
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))
    jobs: list[dict] = []

    def delay(path: str, **kwargs):
        jobs.append({"content": Path(path).read_bytes(), **kwargs})
        return SimpleNamespace(id=f"task-{len(jobs)}")

    monkeypatch.setattr("app.api.intake.process_document", SimpleNamespace(delay=delay))
    monkeypatch.setattr("app.api.intake.convert_to_pdf", SimpleNamespace(delay=delay))
    return jobs


def _password(db: Session, owner: str = "alice", scopes: list[str] | None = None) -> str:
    row, password = scan_apps.create_connection(db, owner, "phone")
    if scopes is not None:
        row.scopes = json.dumps(scopes)
        db.commit()
    return password


def _token(password: str) -> dict[str, str]:
    return {"Authorization": f"Token {password}"}


def _names(response) -> list[str]:
    assert response.status_code == 207
    return [one.text for one in ElementTree.fromstring(response.content).iter("{DAV:}href")]


# ---------------------------------------------------------------------------
# What a password opens
# ---------------------------------------------------------------------------


def test_scan_password_opens_only_the_inboxes() -> None:
    for method, path in [("PUT", "/dav/a.pdf"), ("PROPFIND", "/dav"), ("POST", UPLOAD), ("GET", "/paperless/api")]:
        assert token_allows(["scan"], method, path)
        assert token_allows(["upload"], method, path)
        assert not token_allows(["read", "profile:read"], method, path)
    for method, path in [
        ("GET", "/api/files"),
        ("POST", "/api/ui-upload"),
        ("GET", "/davos"),
        ("GET", "/paperless-imports"),
        ("POST", "/api/scan-apps"),
        ("GET", "/api/api-tokens/"),
    ]:
        assert not token_allows(["scan"], method, path)
    assert "scan" not in SCOPES  # nobody can choose it when creating an API token


def test_scan_password_cannot_read_anything(client: TestClient, db_session: Session, queued) -> None:
    headers = {"Authorization": f"Bearer {_password(db_session)}"}
    for path in ("/api/files", "/api/scan-apps", "/api/api-tokens/", "/api/search?q=a"):
        assert client.get(path, headers=headers).status_code in (401, 403), path


def test_other_scopes_are_refused(client: TestClient, db_session: Session, queued) -> None:
    password = _password(db_session, scopes=["read"])
    assert client.put("/dav/a.pdf", content=PDF, auth=("x", password)).status_code == 403
    assert client.post(UPLOAD, headers=_token(password), files={"document": ("a.pdf", PDF)}).status_code == 403
    assert queued == []


@pytest.mark.parametrize("state", ["wrong", "revoked", "expired"])
def test_invalid_passwords_are_refused(client: TestClient, db_session: Session, queued, state: str) -> None:
    password = _password(db_session)
    row = db_session.query(ApiToken).one()
    if state == "wrong":
        password += "x"
    elif state == "revoked":
        assert scan_apps.remove_connection(db_session, "alice", row.id)
    else:
        row.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
        db_session.commit()
    dav = client.put("/dav/a.pdf", content=PDF, auth=("x", password))
    assert dav.status_code == 401
    assert dav.headers["www-authenticate"].startswith("Basic ")
    paperless = client.get("/paperless/api/profile/", headers=_token(password))
    assert paperless.status_code == 401
    assert paperless.json() == {"detail": "Invalid token."}
    assert paperless.headers["www-authenticate"] == "Token"
    login = client.post("/paperless/api/token/", json={"username": "x", "password": password})
    assert login.status_code == 400
    assert queued == []


def test_nothing_answers_while_switched_off(client: TestClient, db_session: Session, queued, monkeypatch) -> None:
    password = _password(db_session)
    monkeypatch.setattr(settings, "scan_app_intake_enabled", False)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    assert client.put("/dav/a.pdf", content=PDF, auth=("x", password)).status_code == 404
    assert client.get("/paperless/api/profile/", headers=_token(password)).status_code == 404
    assert client.post("/paperless/api/token/", json={"password": password}).status_code == 404
    assert client.get("/api/scan-apps").status_code == 404
    assert client.get("/account/scan-apps", follow_redirects=False).status_code == 302


def test_a_browser_session_never_counts(client: TestClient, queued, monkeypatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    assert client.put("/dav/a.pdf", content=PDF).status_code == 401
    assert client.post(UPLOAD, files={"document": ("a.pdf", PDF)}).status_code == 401


def test_sign_in_is_rewritten_and_cookies_are_removed_before_csrf() -> None:
    app = FastAPI()

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    def echo(request: Request) -> dict:
        return {
            "auth": request.headers.get("authorization"),
            "cookie": request.headers.get("cookie"),
            "path": request.url.path,
        }

    app.add_middleware(CSRFMiddleware, config=SimpleNamespace(auth_enabled=True))
    app.add_middleware(SessionMiddleware, secret_key="x" * 32)
    app.add_middleware(ScanAppAuthMiddleware)
    basic = base64.b64encode("me:de_a:b".encode()).decode()
    with TestClient(app) as client:
        client.cookies.set("session", "stolen")
        for sent, seen in [("Token de_x", "Bearer de_x"), (f"Basic {basic}", "Bearer de_a:b"), ("Basic !", "Basic !")]:
            answer = client.post("/paperless/api/token/", headers={"Authorization": sent})
            assert answer.json() == {"auth": seen, "cookie": None, "path": "/paperless/api/token"}
            assert "set-cookie" not in answer.headers
        # Everywhere else nothing changes: the header stays, and a change without a CSRF token is refused.
        assert client.get("/api/x", headers={"Authorization": "Token de_x"}).json()["auth"] == "Token de_x"
        assert client.post("/api/x", headers={"Authorization": "Token de_x"}).status_code == 403
    assert not is_scan_app_path("/davos")
    assert not is_scan_app_path("/api/dav/")


def test_large_scans_pass_the_limit_for_plain_bodies() -> None:
    app = FastAPI()

    @app.put("/{path:path}")
    async def size(request: Request) -> int:
        return len(await request.body())

    app.add_middleware(
        RequestSizeLimitMiddleware, config=SimpleNamespace(max_request_body_size=10, max_upload_size=100)
    )
    with TestClient(app) as client:
        assert client.put("/dav/a.pdf", content=b"x" * 50).json() == 50
        assert client.put("/dav/a.pdf", content=b"x" * 101).status_code == 413
        assert client.put("/other", content=b"x" * 50).status_code == 413


# ---------------------------------------------------------------------------
# Account API and page
# ---------------------------------------------------------------------------


def test_connections_belong_to_one_person(client: TestClient, db_session: Session, queued, monkeypatch) -> None:
    monkeypatch.setattr("app.auth.AUTH_ENABLED", False)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    created = client.post("/api/scan-apps", json={"name": "  Phone "})
    assert created.status_code == 201
    assert created.headers["cache-control"] == "no-store"
    password = created.json()["password"]
    row = db_session.query(ApiToken).one()
    assert (row.owner_id, row.name, row.token_hash) == ("alice", "Phone", hash_token(password))

    state = client.get("/api/scan-apps")
    assert password not in state.text
    assert state.json()["webdav_url"] == "https://docs.example.com/dav/"
    assert state.json()["paperless_url"] == "https://docs.example.com/paperless"
    assert [one["name"] for one in state.json()["connections"]] == ["Phone"]
    assert client.post("/api/scan-apps", json={"name": "  "}).status_code == 422

    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "bob"})
    assert client.get("/api/scan-apps").json()["connections"] == []
    assert client.delete(f"/api/scan-apps/{row.id}").status_code == 404
    assert client.put("/dav/a.pdf", content=PDF, auth=("x", password)).status_code == 401  # bob's session is ignored

    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    assert client.delete(f"/api/scan-apps/{row.id}").status_code == 204
    db_session.expire_all()
    assert db_session.query(ApiToken).one().is_active is False


def test_times_carry_their_zone(client: TestClient, db_session: Session, queued, monkeypatch) -> None:
    """Without a zone the browser reads the time as local, so it was an hour behind in Germany."""
    monkeypatch.setattr("app.auth.AUTH_ENABLED", False)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    client.post("/api/scan-apps", json={"name": "Scanner"})
    db_session.query(ApiToken).one().last_used_at = datetime(2026, 12, 24, 21, 40)
    db_session.commit()
    scan_app = client.get("/api/scan-apps").json()["connections"][0]
    assert scan_app["last_used_at"] in ("2026-12-24T21:40:00Z", "2026-12-24T21:40:00+00:00")


def test_other_tokens_are_not_touched(db_session: Session) -> None:
    _password(db_session, scopes=["*"])
    assert scan_apps.connections(db_session, "alice") == []
    assert not scan_apps.remove_connection(db_session, "alice", db_session.query(ApiToken).one().id)


def test_number_of_connections_is_limited(client: TestClient, db_session: Session, queued, monkeypatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr(scan_apps, "MAX_CONNECTIONS", 1)
    _password(db_session)
    assert client.post("/api/scan-apps", json={"name": "two"}).status_code == 409


# ---------------------------------------------------------------------------
# WebDAV
# ---------------------------------------------------------------------------


def test_webdav_upload_becomes_a_document_of_its_owner(client: TestClient, db_session: Session, queued) -> None:
    auth = ("anything", _password(db_session))
    assert client.request("OPTIONS", "/dav/", auth=auth).headers["dav"] == "1"
    assert _names(client.request("PROPFIND", "/dav/", auth=auth, headers={"Depth": "1"})) == ["/dav/"]
    assert client.request("MKCOL", "/dav/Scans", auth=auth).status_code == 201
    assert client.head("/dav/Scans/Br%C3%BCcke%20%26%201.pdf", auth=auth).status_code == 404

    saved = client.put("/dav/Scans/Br%C3%BCcke%20%26%201.pdf", content=PDF, auth=auth)
    assert saved.status_code == 201
    assert queued == [{"content": PDF, "original_filename": "Brücke _ 1.pdf", "owner_id": "alice"}]

    listing = client.request("PROPFIND", "/dav/Scans/", auth=auth, headers={"Depth": "1"})
    assert _names(listing) == ["/dav/Scans/", "/dav/Scans/Br%C3%BCcke%20%26%201.pdf"]
    assert f"<D:getcontentlength>{len(PDF)}</D:getcontentlength>" in listing.text
    assert client.head("/dav/Scans/Br%C3%BCcke%20%26%201.pdf", auth=auth).headers["content-length"] == str(len(PDF))
    assert client.get("/dav/Scans/Br%C3%BCcke%20%26%201.pdf", auth=auth).status_code == 403
    assert client.put("/dav/Scans/Br%C3%BCcke%20%26%201.pdf", content=PDF, auth=auth).status_code == 204


def test_webdav_shows_uploads_only_to_the_same_connection(client: TestClient, db_session: Session, queued) -> None:
    mine = ("x", _password(db_session))
    assert client.put("/dav/a.pdf", content=PDF, auth=mine).status_code == 201
    for owner in ("alice", "bob"):
        other = ("x", _password(db_session, owner))
        assert _names(client.request("PROPFIND", "/dav/", auth=other)) == ["/dav/"]
        assert client.request("PROPFIND", "/dav/a.pdf", auth=other).status_code == 404
    db_session.query(DocumentIntake).update({"created_at": datetime.now(timezone.utc) - timedelta(days=2)})
    db_session.commit()
    assert _names(client.request("PROPFIND", "/dav/", auth=mine)) == ["/dav/"]


@pytest.mark.parametrize("method", ["DELETE", "MOVE", "COPY", "LOCK", "PROPPATCH", "POST"])
def test_webdav_changes_nothing(client: TestClient, db_session: Session, queued, method: str) -> None:
    assert client.request(method, "/dav/a.pdf", auth=("x", _password(db_session))).status_code == 405


def test_webdav_refuses_what_is_not_a_document(client: TestClient, db_session: Session, queued, tmp_path) -> None:
    auth = ("x", _password(db_session))
    assert client.put("/dav/a.exe", content=b"MZ", auth=auth).status_code == 415
    assert client.put("/dav/folder/", content=PDF, auth=auth).status_code == 409
    assert client.put("/dav/a.pdf", content=PDF, auth=auth, headers={"Content-Range": "bytes 0-1/2"}).status_code == 400
    # Helper files and the empty file some programs create first are accepted and dropped.
    assert client.put("/dav/._a.pdf", content=PDF, auth=auth).status_code == 201
    assert client.put("/dav/a.pdf", content=b"", auth=auth).status_code == 201
    assert queued == []
    assert not list(tmp_path.glob("intake_*"))


def test_webdav_recognises_a_pdf_without_extension(client: TestClient, db_session: Session, queued) -> None:
    assert client.put("/dav/scan0001", content=PDF, auth=("x", _password(db_session))).status_code == 201
    assert queued[0]["original_filename"] == "scan0001.pdf"


def test_webdav_throws_a_broken_upload_away(client: TestClient, db_session: Session, queued, tmp_path) -> None:
    auth = ("x", _password(db_session))
    broken = client.put("/dav/a.pdf", content=iter([PDF]), auth=auth, headers={"Content-Length": "999"})
    assert broken.status_code == 400
    assert queued == []
    assert not list(tmp_path.glob("intake_*"))
    assert client.request("PROPFIND", "/dav/a.pdf", auth=auth).status_code == 404


def test_webdav_says_storage_full_when_the_plan_is_used_up(client: TestClient, db_session: Session, queued) -> None:
    from app.utils.subscription import QuotaExceeded

    with patch("app.utils.subscription.check_upload_allowed", side_effect=QuotaExceeded("used up", "monthly", 1, 1)):
        assert client.put("/dav/a.pdf", content=PDF, auth=("x", _password(db_session))).status_code == 507


def test_path_tricks_stay_a_plain_name(client: TestClient, db_session: Session, queued, tmp_path) -> None:
    auth = ("x", _password(db_session))
    assert client.put("/dav/%2e%2e/%2e%2e/etc/a..%5c..%5cpasswd.pdf", content=PDF, auth=auth).status_code == 201
    assert "/" not in queued[0]["original_filename"]
    assert ".." not in queued[0]["original_filename"]
    assert len(list(tmp_path.glob("intake_*.pdf"))) == 1


def test_inboxes_are_open_when_sign_in_is_off(client: TestClient, queued, monkeypatch) -> None:
    monkeypatch.setattr(settings, "auth_enabled", False)
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    assert client.put("/dav/a.pdf", content=PDF).status_code == 201
    assert client.post("/paperless/api/token/", data={"username": "a", "password": "b"}).json() == {"token": "b"}
    assert client.post(UPLOAD, headers=_token("b"), files={"document": ("a.pdf", PDF)}).status_code == 200
    assert [job["owner_id"] for job in queued] == [None, None]


# ---------------------------------------------------------------------------
# Paperless-compatible interface
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["json", "data"])
def test_paperless_sign_in_returns_the_password_as_token(client, db_session: Session, queued, kind: str) -> None:
    password = _password(db_session)
    answer = client.post("/paperless/api/token/", **{kind: {"username": "me", "password": password}})
    assert answer.status_code == 200
    assert answer.json() == {"token": password}
    assert client.get("/paperless/api/token/", headers=_token(password)).status_code == 404


def test_paperless_connection_test_and_empty_lists(client: TestClient, db_session: Session, queued) -> None:
    headers = _token(_password(db_session))
    settings_answer = client.get("/paperless/api/ui_settings/", headers=headers)
    assert settings_answer.headers["x-api-version"] == "10"
    assert "add_document" in settings_answer.json()["permissions"]
    assert "alice" not in client.get("/paperless/api/profile/", headers=headers).text
    for name in ("", "remote_version/", "statistics/"):
        assert client.get(f"/paperless/api/{name}", headers=headers).status_code == 200
    for path in ("tags/", "tags", "documents/?page=1", "correspondents/", "document_types/", "custom_fields/"):
        answer = client.get(f"/paperless/api/{path}", headers=headers, follow_redirects=False)
        assert answer.status_code == 200
        assert (answer.json()["count"], answer.json()["results"]) == (0, [])
    assert client.post("/paperless/api/tags/", headers=headers, json={"name": "x"}).status_code == 403
    missing = client.get("/paperless/api/documents/7/", headers={**headers, "Accept": "text/html"})
    assert (missing.status_code, missing.json()) == (404, {"detail": "Not found."})


def test_paperless_never_shows_documents(client: TestClient, db_session: Session, queued) -> None:
    db_session.add(
        FileRecord(filehash="h", original_filename="a.pdf", local_filename="a", file_size=1, owner_id="alice")
    )
    db_session.commit()
    headers = _token(_password(db_session))
    assert client.get("/paperless/api/documents/", headers=headers).json()["count"] == 0
    assert client.get("/paperless/api/statistics/", headers=headers).json()["documents_total"] == 0


def test_paperless_upload_and_its_task(client: TestClient, db_session: Session, queued) -> None:
    headers = _token(_password(db_session))
    data = {"title": "Bill", "tags": "3"}
    sent = client.post(UPLOAD, headers=headers, data=data, files={"document": ("a.pdf", PDF, "application/pdf")})
    assert (sent.status_code, sent.json()) == (200, "task-1")
    assert queued == [{"content": PDF, "original_filename": "a.pdf", "owner_id": "alice"}]

    def task(version: str = "") -> dict | list:
        accept = {"Accept": f"application/json{version}"}
        return client.get("/paperless/api/tasks/?task_id=task-1", headers={**headers, **accept}).json()

    assert task()["results"][0]["status"] == "pending"
    db_session.add(ProcessingLog(task_id="task-1", step_name="process_document", status="in_progress"))
    db_session.commit()
    assert task()["results"][0]["status"] == "started"
    record = FileRecord(filehash="h", original_filename="a.pdf", local_filename="a", file_size=1, owner_id="alice")
    db_session.add(record)
    db_session.flush()
    db_session.add(ProcessingLog(task_id="task-1", step_name="check_text", status="success", file_id=record.id))
    db_session.commit()

    new = task("; version=10")["results"][0]
    assert (new["status"], new["result_data"]) == ("success", {"document_id": record.id})
    assert new["date_created"].endswith("Z")  # apps refuse a time without its zone
    old = task("; version=9")[0]
    assert (old["status"], old["related_document"]) == ("SUCCESS", record.id)
    assert client.get(f"/paperless/api/tasks/{new['id']}/", headers=headers).json()["task_id"] == "task-1"
    too_new = client.get("/paperless/api/tasks/", headers={**headers, "Accept": "application/json; version=11"})
    assert too_new.status_code == 406

    for owner in ("alice", "bob"):
        other = _token(_password(db_session, owner))
        assert client.get("/paperless/api/tasks/", headers=other).json()["results"] == []
        assert client.get(f"/paperless/api/tasks/{new['id']}/", headers=other).status_code == 404


def test_paperless_reports_a_failed_conversion(client: TestClient, db_session: Session, queued) -> None:
    headers = _token(_password(db_session))
    client.post(UPLOAD, headers=headers, files={"document": ("a.jpg", b"x", "image/jpeg")})
    db_session.add(ProcessingLog(task_id="task-1", step_name="convert_to_pdf", status="failure", message="/secret"))
    db_session.commit()
    answer = client.get("/paperless/api/tasks/", headers=headers)
    assert answer.json()["results"][0]["status"] == "failure"
    assert "/secret" not in answer.text


def test_paperless_upload_without_a_file(client: TestClient, db_session: Session, queued) -> None:
    answer = client.post(
        UPLOAD, headers=_token(_password(db_session)), data={"title": "x"}, files={"other": ("a", b"")}
    )
    assert (answer.status_code, answer.json()) == (400, {"document": ["No file was submitted."]})


def test_repeated_paperless_upload_arrives_once_but_a_failed_one_again(client, db_session: Session, queued) -> None:
    headers = {**_token(_password(db_session)), "X-Idempotency-Key": "k1"}

    def send(headers: dict[str, str]):
        return client.post(UPLOAD, headers=headers, files={"document": ("a.pdf", PDF, "application/pdf")})

    assert [send(headers).json(), send(headers).json()] == ["task-1", "task-1"]
    other = {**_token(_password(db_session, "bob")), "X-Idempotency-Key": "k1"}
    assert send(other).json() == "task-2"
    db_session.query(DocumentIntake).update({"state": "failed"})
    db_session.commit()
    assert send(headers).json() == "task-3"
