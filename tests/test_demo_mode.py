"""Public demo mode (#1534): generator, throwaway accounts, replay, guard, expiry and no network."""

import datetime as dt
import importlib.util
import json
import socket
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.middleware.demo_guard import DemoGuardMiddleware
from app.models import DemoAccount, FileRecord, LocalUser, UserProfile
from app.utils import demo

NOW = dt.datetime(2026, 12, 19, 12, 0, tzinfo=dt.timezone.utc)
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _demo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    # A demo instance runs without search and vector services, so deleting an account needs no network.
    monkeypatch.setattr(settings, "enable_search", False)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    monkeypatch.setattr(settings, "meilisearch_deletion_mode", "never_used")
    monkeypatch.setattr(settings, "vector_index_deletion_mode", "never_used")
    demo._starts.clear()


def test_generator_is_deterministic_and_matches_the_committed_file() -> None:
    spec = importlib.util.spec_from_file_location("generate_stacks", ROOT / "scripts" / "demo" / "generate_stacks.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    first = json.dumps(module.build(), ensure_ascii=False, sort_keys=True)
    assert first == json.dumps(module.build(), ensure_ascii=False, sort_keys=True)
    assert json.loads(first) == json.loads((ROOT / "app" / "demo" / "stacks.json").read_text(encoding="utf-8"))


def test_sample_letters_use_only_invented_data() -> None:
    text = (ROOT / "app" / "demo" / "stacks.json").read_text(encoding="utf-8")
    assert "DE89 3704 0044 0532 0130 00" in text  # the documented test IBAN
    stacks = demo.load_stacks()
    assert set(stacks) == {"mixed", "no_sheets", "skewed"}
    assert [len(s["letters"]) for s in stacks.values()] == [5, 4, 3]
    assert "@" not in text.replace("demo.invalid", "")


def test_start_creates_a_throwaway_account_in_its_own_tribe(db_session: Session) -> None:
    user = demo.start_demo(db_session, "1.2.3.4", NOW)
    assert demo.is_demo_owner(user.email)
    account = db_session.query(DemoAccount).filter_by(owner_id=user.email).one()
    assert account.client_hash and "1.2.3.4" not in account.client_hash
    expires = account.expires_at.replace(tzinfo=dt.timezone.utc)
    assert expires == NOW + dt.timedelta(minutes=60)
    other = demo.start_demo(db_session, "1.2.3.4", NOW)
    from app.utils.tribe_scope import personal_tribe_id

    assert personal_tribe_id(user.email) != personal_tribe_id(other.email)


def test_start_is_rate_limited_per_address() -> None:
    assert not any(demo.start_limited("9.9.9.9", now=100.0 + i) for i in range(demo.STARTS_PER_HOUR))
    assert demo.start_limited("9.9.9.9", now=200.0)
    assert not demo.start_limited("8.8.8.8", now=200.0)
    assert not demo.start_limited("9.9.9.9", now=100.0 + 3601)


def test_replay_creates_named_files_without_ai(db_session: Session) -> None:
    user = demo.start_demo(db_session, "1.2.3.4", NOW)
    files = demo.replay_stack(db_session, user.email, "mixed")
    assert len(files) == 5
    assert all(f["filename"].endswith(".pdf") and f["filename"][:4] == "2026" for f in files)
    rows = db_session.query(FileRecord).filter_by(owner_id=user.email).all()
    assert len(rows) == 5
    assert all(Path(str(r.processed_file_path)).read_bytes().startswith(b"%PDF") for r in rows)
    assert {m["kind"] for m in demo.folder_view(db_session, user.email)}
    with pytest.raises(KeyError):
        demo.replay_stack(db_session, user.email, "nope")
    with pytest.raises(ValueError):
        demo.replay_stack(db_session, "alice@example.com", "mixed")


def test_no_outbound_network_during_a_demo_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("outbound network call in demo mode")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket, "create_connection", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    import httpx
    import requests

    monkeypatch.setattr(requests.Session, "request", fail)
    monkeypatch.setattr(httpx.Client, "request", fail)
    user = demo.start_demo(db_session, "1.2.3.4", NOW)
    for key in demo.load_stacks():
        demo.replay_stack(db_session, user.email, key)
    assert demo.expire_demo_accounts(db_session, NOW + dt.timedelta(minutes=61)) == 1


def test_accounts_and_files_are_gone_after_expiry(db_session: Session, tmp_path: Path) -> None:
    old_email = str(demo.start_demo(db_session, "1.1.1.1", NOW).email)
    fresh_email = str(demo.start_demo(db_session, "2.2.2.2", NOW + dt.timedelta(minutes=30)).email)
    demo.replay_stack(db_session, old_email, "mixed")
    demo.replay_stack(db_session, fresh_email, "skewed")
    paths = [Path(str(r.processed_file_path)) for r in db_session.query(FileRecord).filter_by(owner_id=old_email)]
    assert paths and all(p.exists() for p in paths)
    assert demo.expire_demo_accounts(db_session, NOW + dt.timedelta(minutes=59)) == 0
    assert demo.expire_demo_accounts(db_session, NOW + dt.timedelta(minutes=61)) == 1
    assert db_session.query(FileRecord).filter_by(owner_id=old_email).count() == 0
    assert db_session.query(LocalUser).filter_by(email=old_email).count() == 0
    assert db_session.query(UserProfile).filter_by(user_id=old_email).count() == 0
    assert db_session.query(DemoAccount).filter_by(owner_id=old_email).count() == 0
    assert not any(p.exists() for p in paths)
    assert db_session.query(FileRecord).filter_by(owner_id=fresh_email).count() == 3
    assert demo.expire_demo_accounts(db_session, NOW + dt.timedelta(minutes=61), everything=True) == 1
    assert db_session.query(DemoAccount).count() == 0


def _guarded_app() -> TestClient:
    app = FastAPI()

    @app.get("/become-demo")
    def become(request: __import__("starlette.requests", fromlist=["Request"]).Request) -> dict[str, str]:
        request.session["user"] = {"sub": "demo-abc123@demo.invalid", "id": "demo-abc123@demo.invalid"}
        return {"ok": "demo"}

    @app.get("/become-real")
    def real(request: __import__("starlette.requests", fromlist=["Request"]).Request) -> dict[str, str]:
        request.session["user"] = {"sub": "alice@example.com", "id": "alice@example.com"}
        return {"ok": "real"}

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def catch_all(path: str) -> dict[str, str]:
        return {"ok": path}

    app.add_middleware(DemoGuardMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="test")
    return TestClient(app)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/upload"),
        ("POST", "/api/process-url"),
        ("POST", "/api/user-integrations"),
        ("PUT", "/api/user-integrations/1"),
        ("POST", "/api/imap-accounts"),
        ("POST", "/api/watch-folders"),
        ("PUT", "/api/ai-keys"),
        ("POST", "/api/api-tokens"),
        ("DELETE", "/api/files/1"),
        ("PATCH", "/api/files/1"),
        ("POST", "/api/settings/openai_api_key"),
        ("POST", "/something/added/later"),
        ("GET", "/dropbox/authorize"),
        ("GET", "/google-drive/authorize"),
    ],
)
def test_demo_visitor_cannot_change_anything(method: str, path: str) -> None:
    client = _guarded_app()
    client.get("/become-demo")
    assert client.request(method, path).status_code == 403


def test_demo_visitor_can_read_use_the_demo_and_log_out() -> None:
    client = _guarded_app()
    client.get("/become-demo")
    assert client.get("/files").status_code == 200
    assert client.post("/demo/scan/mixed").status_code == 200
    assert client.get("/logout").status_code == 200


def test_other_users_are_not_affected_by_the_guard() -> None:
    client = _guarded_app()
    client.get("/become-real")
    assert client.post("/api/upload").status_code == 200
    anonymous = _guarded_app()
    assert anonymous.post("/api/upload").status_code == 200


def test_demo_pages_are_404_when_demo_mode_is_off(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "demo_mode", False)
    assert client.get("/demo").status_code == 404
    assert client.post("/demo/scan/mixed").status_code == 404


def test_demo_page_shows_the_start_button(client: TestClient) -> None:
    response = client.get("/demo")
    assert response.status_code == 200
    assert "/demo/start" in response.text


def test_start_signs_the_visitor_in_and_scan_fills_the_folder(client: TestClient, db_session: Session) -> None:
    page = client.get("/demo")
    token = page.text.split('name="csrf_token" value="')[1].split('"')[0] if 'name="csrf_token"' in page.text else ""
    started = client.post("/demo/start", data={"csrf_token": token}, follow_redirects=False)
    assert started.status_code == 303
    assert db_session.query(DemoAccount).count() == 1
    running = client.get("/demo")
    assert running.status_code == 200 and "data-steps" in running.text
    scanned = client.post("/demo/scan/mixed", headers={"X-CSRF-Token": token})
    assert scanned.status_code == 200 and len(scanned.json()["files"]) == 5
    assert client.post("/demo/scan/unknown", headers={"X-CSRF-Token": token}).status_code == 404
