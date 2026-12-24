"""API token scopes (#1580): parsing, route mapping, enforcement, token API, tax rules and MCP report."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.api_tokens import generate_api_token, hash_token
from app.config import settings
from app.mcp_server import DocuElevateClient, report_token_scopes
from app.models import ApiToken, FileRecord, TaxItem
from app.utils.token_scopes import (
    AGENT_READ_ONLY,
    ALL,
    SCOPES,
    parse_scopes,
    required_scope,
    token_allows,
    validate_scopes,
)
from app.utils.tribe_scope import ensure_document_scope

OWNER = "alice"

# One endpoint per scope (acceptance: "Tests für je einen Endpunkt pro Bereich").
SCOPE_ENDPOINTS = [
    ("read", "GET", "/api/files"),
    ("read_fulltext", "GET", "/api/knowledge/documents/7"),
    ("tax:read", "GET", "/api/tax-items"),
    ("tax:write", "POST", "/api/files/7/tax-items"),
    ("profile:read", "GET", "/api/account/context"),
    ("profile:write", "PUT", "/api/account/context"),
    ("payments:read", "GET", "/api/payments/2026/missing"),
    ("questions:answer", "POST", "/api/attention/items/7/answer"),
    ("upload", "POST", "/api/ui-upload"),
    ("upload", "PUT", "/api/receipt-months/2026-11/accounts/7"),
    ("profile:read", "GET", "/api/receipt-months/2026-11/statements"),
]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, ""])
def test_missing_scopes_mean_everything(raw) -> None:
    assert parse_scopes(raw) == [ALL]


@pytest.mark.parametrize("raw", ["not json", "[]", '"read"', "[1, 2]", "{}"])
def test_unreadable_scopes_fail_closed(raw) -> None:
    assert parse_scopes(raw) == []
    assert not token_allows(parse_scopes(raw), "GET", "/api/files")


def test_parse_reads_lists() -> None:
    assert parse_scopes('["read", "tax:read"]') == ["read", "tax:read"]
    assert parse_scopes(["read"]) == ["read"]


def test_validate_rejects_unknown_and_empty() -> None:
    with pytest.raises(ValueError):
        validate_scopes(["read", "admin"])
    with pytest.raises(ValueError):
        validate_scopes([])
    assert validate_scopes(["read", "read", "tax:read"]) == ["read", "tax:read"]
    assert validate_scopes(["read", ALL]) == [ALL]


def test_agent_preset_matches_issue() -> None:
    assert set(AGENT_READ_ONLY) == {"read", "tax:read", "profile:read", "questions:write"}
    assert set(AGENT_READ_ONLY) <= set(SCOPES)


@pytest.mark.parametrize(("scope", "method", "path"), SCOPE_ENDPOINTS)
def test_each_scope_opens_its_endpoint_and_nothing_else_does(scope, method, path) -> None:
    assert required_scope(method, path) == scope
    assert token_allows([scope], method, path)
    others = [s for s in SCOPES if s not in (scope, ALL)]
    assert not token_allows(others, method, path)
    assert token_allows([ALL], method, path)


def test_unlisted_routes_are_denied_for_limited_tokens() -> None:
    for method, path in [
        ("DELETE", "/api/files/7"),
        ("POST", "/api/api-tokens"),
        ("POST", "/api/tax-folder/bulk-confirm"),
        ("GET", "/api/admin/users"),
    ]:
        assert required_scope(method, path) is None
        assert not token_allows(list(SCOPES[:-1]), method, path)
        assert token_allows([ALL], method, path)


def test_head_and_trailing_slash_map_like_get() -> None:
    assert required_scope("HEAD", "/api/files/") == "read"


def test_current_endpoint_is_open_to_every_token() -> None:
    assert token_allows(["upload"], "GET", "/api/api-tokens/current")


# ---------------------------------------------------------------------------
# End to end through the real auth path
# ---------------------------------------------------------------------------


@pytest.fixture
def bearer(db_session: Session, monkeypatch: pytest.MonkeyPatch):
    """Route bearer look-ups to the test database and return a token factory."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))

    def make(scopes: list[str] | None = None, owner: str = OWNER) -> dict[str, str]:
        plaintext = generate_api_token()
        token = ApiToken(
            owner_id=owner,
            name="t",
            token_hash=hash_token(plaintext),
            token_prefix=plaintext[:12],
            expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        )
        if scopes is not None:
            token.scopes = json.dumps(scopes)
        db_session.add(token)
        db_session.commit()
        return {"Authorization": f"Bearer {plaintext}"}

    return make


def _file(db: Session, owner: str = OWNER) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{owner}-{db.query(FileRecord).count()}",
        original_filename="a.pdf",
        local_filename="a.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
    )
    db.add(record)
    db.commit()
    return record


def test_old_tokens_keep_working(client: TestClient, db_session: Session, bearer) -> None:
    headers = bearer()  # no scopes given: the column default applies, like every token made before #1580
    stored = db_session.query(ApiToken).one()
    assert parse_scopes(stored.scopes) == [ALL]
    assert client.get("/api/files", headers=headers).status_code == 200
    assert client.get("/api/tax-items", headers=headers).status_code == 200
    created = client.post("/api/api-tokens/", json={"name": "child"}, headers=headers)
    assert created.status_code == 201
    assert created.json()["scopes"] == [ALL]


def test_missing_scope_gives_403(client: TestClient, bearer) -> None:
    headers = bearer(["tax:read"])
    denied = client.get("/api/files", headers=headers)
    assert denied.status_code == 403
    assert "read" in denied.json()["detail"]
    assert client.get("/api/tax-items", headers=headers).status_code == 200


def test_limited_token_cannot_make_tokens(client: TestClient, bearer) -> None:
    headers = bearer(list(AGENT_READ_ONLY))
    assert client.post("/api/api-tokens/", json={"name": "x"}, headers=headers).status_code == 403
    assert client.get("/api/api-tokens/", headers=headers).status_code == 403


def test_current_reports_scopes(client: TestClient, bearer) -> None:
    headers = bearer(["upload"])
    body = client.get("/api/api-tokens/current", headers=headers).json()
    assert body["scopes"] == ["upload"]
    assert body["name"] == "t"


def test_current_is_404_without_token(client: TestClient, bearer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": OWNER})
    assert client.get("/api/api-tokens/current").status_code == 404


def test_agent_tax_write_only_suggests(client: TestClient, db_session: Session, bearer) -> None:
    headers = bearer(["tax:read", "tax:write"])
    record = _file(db_session)
    created = client.post(f"/api/files/{record.id}/tax-items", json={"category": "health"}, headers=headers)
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "suggested"
    item_id = created.json()["id"]
    confirm = client.patch(f"/api/tax-items/{item_id}", json={"status": "confirmed"}, headers=headers)
    assert confirm.status_code == 403
    assert client.patch(f"/api/tax-items/{item_id}", json={"note": "x"}, headers=headers).status_code == 200
    db_session.expire_all()
    assert db_session.get(TaxItem, item_id).status == "suggested"


def test_agent_cannot_change_a_confirmed_item(client: TestClient, db_session: Session, bearer) -> None:
    record = _file(db_session)
    item = TaxItem(
        file_id=record.id,
        owner_id=OWNER,
        tax_year=2026,
        person_owner_id=OWNER,
        category="health",
        source="user",
        status="confirmed",
    )
    db_session.add(item)
    db_session.commit()
    agent = bearer(["tax:write"])
    assert client.patch(f"/api/tax-items/{item.id}", json={"note": "x"}, headers=agent).status_code == 409


# ---------------------------------------------------------------------------
# Token API validation
# ---------------------------------------------------------------------------


@pytest.fixture
def owner_client(client: TestClient):
    from app.api.api_tokens import _get_owner_id
    from app.main import app

    app.dependency_overrides[_get_owner_id] = lambda: OWNER
    yield client
    app.dependency_overrides.pop(_get_owner_id, None)


def test_create_limited_token_needs_short_expiry(owner_client: TestClient) -> None:
    scopes = list(AGENT_READ_ONLY)
    assert owner_client.post("/api/api-tokens/", json={"name": "a", "scopes": scopes}).status_code == 422
    too_long = {"name": "a", "scopes": scopes, "expires_in_days": 400}
    assert owner_client.post("/api/api-tokens/", json=too_long).status_code == 422
    ok = owner_client.post("/api/api-tokens/", json={"name": "a", "scopes": scopes, "expires_in_days": 90})
    assert ok.status_code == 201
    assert ok.json()["scopes"] == sorted(scopes)
    listed = owner_client.get("/api/api-tokens/").json()
    assert listed[0]["scopes"] == sorted(scopes)


def test_create_rejects_unknown_scope(owner_client: TestClient) -> None:
    body = {"name": "a", "scopes": ["read", "root"], "expires_in_days": 30}
    assert owner_client.post("/api/api-tokens/", json=body).status_code == 422


def test_full_token_still_may_live_long(owner_client: TestClient) -> None:
    body = {"name": "ci", "expires_in_days": 3000}
    created = owner_client.post("/api/api-tokens/", json=body)
    assert created.status_code == 201
    assert created.json()["scopes"] == [ALL]


# ---------------------------------------------------------------------------
# MCP server start report
# ---------------------------------------------------------------------------


def _response(payload, status=200):
    item = Mock()
    item.status_code = status
    item.is_redirect = False
    item.json.return_value = payload
    return item


def test_mcp_reports_scopes_and_missing_tools(caplog: pytest.LogCaptureFixture) -> None:
    session = Mock()
    session.request.return_value = _response({"name": "agent", "scopes": ["read"], "expires_at": None})
    client = DocuElevateClient("https://docs.example", "de_secret", session)
    with caplog.at_level("INFO", logger="app.mcp_server"):
        assert report_token_scopes(client) == ["read"]
    assert session.request.call_args.args[1].endswith("/api/api-tokens/current")
    assert "read_fulltext" in caplog.text
    assert "de_secret" not in caplog.text


def test_mcp_report_never_blocks_start() -> None:
    session = Mock()
    session.request.return_value = _response({}, 404)
    assert report_token_scopes(DocuElevateClient("https://docs.example", "de_secret", session)) is None
