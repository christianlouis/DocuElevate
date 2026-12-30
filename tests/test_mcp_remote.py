"""Remote MCP server: OAuth flow, permissions and tools (#1560). All names and documents are invented."""

import base64
import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import itsdangerous
import pytest

from app.config import settings
from app.main import app
from app.models import (
    ApiToken,
    DocumentFact,
    FileRecord,
    McpOAuthClient,
    McpOAuthGrant,
    TaxItem,
    Tenant,
    Tribe,
    TribeMembership,
    UserProfile,
)
from app.services import mcp_actions, mcp_letters, mcp_oauth, mcp_tools
from app.utils import meilisearch_client
from app.utils.session_manager import create_session

BASE = "http://localhost"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
OWNER, MEMBER, STRANGER = "owner@example.com", "member@example.com", "stranger@example.com"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    """Switch the endpoint on for a multi-user installation at http://localhost."""
    monkeypatch.setattr(settings, "mcp_remote_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", BASE)
    # The CSRF middleware reads AUTH_ENABLED when the stack is built: build one for these tests and drop it again.
    monkeypatch.setattr(app, "middleware_stack", None)


@pytest.fixture()
def documents(db_session):
    """Two Tribes: OWNER and MEMBER share one, STRANGER is in another."""
    db_session.add(Tenant(id="t1", name="Tenant"))
    db_session.flush()
    for tribe, users in {"home": (OWNER, MEMBER), "away": (STRANGER,)}.items():
        db_session.add(Tribe(id=tribe, tenant_id="t1", name=tribe))
        db_session.flush()
        for user in users:
            db_session.add(TribeMembership(tenant_id="t1", tribe_id=tribe, user_id=user))

    def add(file_id, owner, tribe, *, private=False, level="C", **meta):
        fields = {"filename": "2026-02-01_Invoice", "absender": "Water Works", "document_type": "Invoice"} | meta
        db_session.add(
            FileRecord(
                id=file_id,
                owner_id=owner,
                tenant_id="t1",
                tribe_id=tribe,
                is_private=private,
                protection_level=level,
                filehash=f"h{file_id}",
                local_filename=f"/tmp/{file_id}.pdf",
                original_filename=f"{file_id}.pdf",
                document_title=f"Document {file_id}",
                file_size=1,
                ocr_text=f"SECRET-TEXT-{file_id} " + "x" * 50,
                ai_metadata=json.dumps(fields | {"summary": f"SUMMARY-{file_id}", "tags": ["water", "house"]}),
                created_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
            )
        )

    add(1, OWNER, "home", filename="2025-06-01_Invoice")
    add(2, OWNER, "home", private=True, absender="City Treasury", document_type="Notice")
    add(3, MEMBER, "home")
    add(4, MEMBER, "home", private=True)
    add(5, STRANGER, "away")
    db_session.flush()
    db_session.add(TaxItem(file_id=1, owner_id=OWNER, tax_year=2025, category="rental", amount_cents=12345))
    db_session.commit()


def sign_in(client, db, user, **extra):
    """Put a real, tracked browser session on the client."""
    token = create_session(db, user).session_token
    data = {"user": {"id": user, "email": user, "preferred_username": user}, "_session_token": token} | extra
    data["csrf_token"] = "csrf"
    value = itsdangerous.TimestampSigner(settings.session_secret).sign(base64.b64encode(json.dumps(data).encode()))
    client.cookies.clear()
    client.cookies.set("session", value.decode())


def register(client, **extra):
    body = {"redirect_uris": [CALLBACK], "client_name": "Test", "token_endpoint_auth_method": "none"} | extra
    return client.post("/register", json=body)


def start(client, client_id, **extra):
    """Open /authorize and return the signed consent request."""
    params = {
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "response_type": "code",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "st&te",
        "scope": "read read_fulltext read_sensitive tax:read offline_access",
        "resource": f"{BASE}/mcp",
    } | extra
    response = client.get("/authorize", params=params, follow_redirects=False)
    assert response.status_code == 302, response.text
    return response.headers["location"]


def consent_value(location):
    assert location.startswith(f"{BASE}/oauth/consent?")
    return parse_qs(urlsplit(location).query)["request"][0]


def decide(client, value, **data):
    form = {"request": value, "csrf_token": "csrf", "decision": "allow", "access": "full"} | data
    return client.post("/oauth/consent", data=form, follow_redirects=False)


def token_request(client, client_id, code, **extra):
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
        "resource": f"{BASE}/mcp",
    } | extra
    return client.post("/token", data=data)


def connect(client, db, user=OWNER, access="full"):
    """Run the whole flow and return ``(client_id, tokens, code)``."""
    client_id = register(client).json()["client_id"]
    sign_in(client, db, user)
    response = decide(client, consent_value(start(client, client_id)), access=access)
    assert response.status_code == 303, response.text
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["state"] == ["st&te"]
    client.cookies.clear()
    tokens = token_request(client, client_id, query["code"][0])
    assert tokens.status_code == 200, tokens.text
    return client_id, tokens.json(), query["code"][0]


def rpc(client, token, method, params=None):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        },
    )


def call(client, tokens, tool, **arguments):
    response = rpc(client, tokens["access_token"], "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    text = result["content"][0]["text"]
    return text if result.get("isError") else json.loads(text)


def ids(result):
    return {doc["document_id"] for doc in result["documents"]}


def refresh(client, client_id, token):
    return client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token})


# -- switch and discovery -----------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "value"),
    [("mcp_remote_enabled", False), ("auth_enabled", False), ("public_base_url", "http://docs.example.com")],
)
def test_everything_is_404_while_unavailable(client, monkeypatch, setting, value):
    monkeypatch.setattr(settings, setting, value)
    for path in (
        "/authorize",
        "/oauth/consent",
        "/account/assistants",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource/mcp",
    ):
        assert client.get(path, follow_redirects=False).status_code == 404, path
    for path in ("/mcp", "/token", "/register", "/revoke"):
        assert client.post(path, json={}).status_code == 404, path


def test_discovery(client):
    """An unauthenticated call points to the metadata, and the metadata fits the endpoint."""
    response = client.post("/mcp", json={})
    assert response.status_code == 401
    pointer = f"{BASE}/.well-known/oauth-protected-resource/mcp"
    assert f'resource_metadata="{pointer}"' in response.headers["www-authenticate"]
    resource = client.get(pointer).json()
    assert resource["resource"] == f"{BASE}/mcp"
    server = client.get("/.well-known/oauth-authorization-server").json()
    assert [url.rstrip("/") for url in resource["authorization_servers"]] == [server["issuer"].rstrip("/")]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["registration_endpoint"] == f"{BASE}/register"
    assert server["scopes_supported"] == list(mcp_oauth.SUPPORTED_SCOPES)


# -- registration and authorization -------------------------------------------


@pytest.mark.security
@pytest.mark.parametrize(
    "uri", ["http://evil.example/cb", "javascript:alert(1)", "myapp://cb", "https://a@evil.example/cb"]
)
def test_unsafe_redirect_addresses_are_refused(client, uri):
    assert register(client, redirect_uris=[uri]).status_code == 400


@pytest.mark.security
def test_registration_is_rate_limited(client):
    codes = [register(client).status_code for _ in range(11)]
    assert codes[:10] == [201] * 10
    assert codes[10] == 429


@pytest.mark.security
def test_unregistered_redirect_address_is_refused(client):
    client_id = register(client).json()["client_id"]
    response = client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": "https://evil.example/cb",
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert response.status_code == 400


@pytest.mark.security
def test_token_for_another_resource_is_refused(client):
    client_id = register(client).json()["client_id"]
    location = start(client, client_id, resource="https://other.example/mcp")
    assert location.startswith(CALLBACK)
    assert "error=invalid_target" in location


def test_loopback_port_may_change(client):
    """Native apps such as Claude Code open a new local port every time."""
    client_id = register(client, redirect_uris=["http://localhost:1111/callback"]).json()["client_id"]
    assert consent_value(start(client, client_id, redirect_uri="http://localhost:2222/callback"))


def test_unused_registrations_are_removed(client, db_session):
    old = datetime.now(timezone.utc) - timedelta(days=31)
    db_session.add(McpOAuthClient(client_id="old", metadata_json="{}", created_at=old))
    db_session.commit()
    register(client)
    db_session.expire_all()
    assert db_session.get(McpOAuthClient, "old") is None


# -- consent page -------------------------------------------------------------


def test_consent_asks_to_sign_in_first(client):
    client_id = register(client).json()["client_id"]
    location = start(client, client_id)
    response = client.get(location, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


def test_consent_page_shows_the_target_and_preselects_nothing(client, db_session):
    client_id = register(client, client_name="<b>Fake</b>").json()["client_id"]
    sign_in(client, db_session, OWNER)
    page = client.get(start(client, client_id))
    assert page.status_code == 200
    assert "Claude wants to read" in page.text
    assert "claude.ai" in page.text
    assert OWNER in page.text
    assert " checked" not in page.text
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.security
def test_unknown_app_gets_a_warning_and_is_escaped(client, db_session):
    uri = "https://tool.example/cb"
    client_id = register(client, client_name="<b>Claude</b>", redirect_uris=[uri]).json()["client_id"]
    sign_in(client, db_session, OWNER)
    page = client.get(start(client, client_id, redirect_uri=uri))
    assert "does not know this app" in page.text
    assert "tool.example" in page.text
    assert "<b>Claude</b>" not in page.text


@pytest.mark.security
def test_forged_consent_request_is_refused(client, db_session):
    sign_in(client, db_session, OWNER)
    assert client.get("/oauth/consent", params={"request": "forged"}).status_code == 400
    assert decide(client, "forged").status_code == 400


def test_consent_page_in_the_new_interface(client, db_session, monkeypatch):
    """The new page asks the same and sends the same fields."""
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    sign_in(client, db_session, OWNER, ui_interface="")
    value = consent_value(start(client, register(client).json()["client_id"]))
    page = client.get("/oauth/consent", params={"request": value}).text
    assert 'data-interface="next"' in page
    assert f'name="request" value="{value}"' in page
    assert 'name="access" value="overview"' in page
    assert 'name="decision" value="deny"' in page
    assert "checked" not in page and "<script src" not in page
    assert decide(client, value).status_code in (302, 303)


@pytest.mark.security
def test_consent_needs_the_csrf_token(client, db_session):
    client_id = register(client).json()["client_id"]
    sign_in(client, db_session, OWNER)
    response = decide(client, consent_value(start(client, client_id)), csrf_token="wrong")
    assert "code=" not in response.headers.get("location", "")
    assert db_session.query(McpOAuthGrant).count() == 0


@pytest.mark.security
def test_consent_needs_a_browser_session(client, db_session):
    client_id = register(client).json()["client_id"]
    value = consent_value(start(client, client_id))
    sign_in(client, db_session, OWNER)
    response = client.post(
        "/oauth/consent",
        data={"request": value, "csrf_token": "csrf", "decision": "allow", "access": "full"},
        headers={"Authorization": "Bearer de_something"},
        follow_redirects=False,
    )
    assert response.status_code in (401, 302)
    assert db_session.query(McpOAuthGrant).count() == 0


def test_deny_and_missing_choice(client, db_session):
    client_id = register(client).json()["client_id"]
    sign_in(client, db_session, OWNER)
    value = consent_value(start(client, client_id))
    location = decide(client, value, decision="deny", access="").headers.get("location", "")
    if not location:  # browsers leave an unchosen radio group out
        form = {"request": value, "csrf_token": "csrf", "decision": "deny"}
        location = client.post("/oauth/consent", data=form, follow_redirects=False).headers["location"]
    assert location == f"{CALLBACK}?error=access_denied&state=st%26te"
    response = client.post("/oauth/consent", data={"request": value, "csrf_token": "csrf", "decision": "allow"})
    assert response.status_code == 400
    assert "Please choose" in response.text
    assert db_session.query(McpOAuthGrant).count() == 0


# -- tokens -------------------------------------------------------------------


@pytest.mark.security
def test_code_needs_the_right_verifier_and_works_once(client, db_session, documents):
    client_id = register(client).json()["client_id"]
    sign_in(client, db_session, OWNER)
    location = decide(client, consent_value(start(client, client_id))).headers["location"]
    code = parse_qs(urlsplit(location).query)["code"][0]
    wrong = token_request(client, client_id, code, code_verifier="w" * 64)
    assert (wrong.status_code, wrong.json()["error"]) == (400, "invalid_grant")
    tokens = token_request(client, client_id, code).json()
    assert tokens["expires_in"] == 3600
    again = token_request(client, client_id, code)
    assert (again.status_code, again.json()["error"]) == (400, "invalid_grant")
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401


@pytest.mark.security
def test_code_belongs_to_its_client(client, db_session):
    first, other = (register(client).json()["client_id"] for _ in range(2))
    sign_in(client, db_session, OWNER)
    location = decide(client, consent_value(start(client, first))).headers["location"]
    assert token_request(client, other, parse_qs(urlsplit(location).query)["code"][0]).status_code == 400


@pytest.mark.security
def test_refresh_rotates_and_reuse_ends_the_connection(client, db_session, documents):
    client_id, tokens, _ = connect(client, db_session)
    new = refresh(client, client_id, tokens["refresh_token"]).json()
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401
    assert rpc(client, new["access_token"], "tools/list").status_code == 200
    # A lost answer may be asked for again for a moment ...
    retry = refresh(client, client_id, tokens["refresh_token"])
    assert retry.status_code == 200
    # ... but not later.
    db_session.query(McpOAuthGrant).update({"rotated_at": datetime.now(timezone.utc) - timedelta(minutes=5)})
    db_session.commit()
    reused = refresh(client, client_id, new["refresh_token"])
    assert (reused.status_code, reused.json()["error"]) == (400, "invalid_grant")
    assert rpc(client, retry.json()["access_token"], "tools/list").status_code == 401


@pytest.mark.security
@pytest.mark.parametrize("column", ["access_expires_at", "expires_at"])
def test_expired_tokens_are_refused(client, db_session, documents, column):
    _, tokens, _ = connect(client, db_session)
    db_session.query(McpOAuthGrant).update({column: datetime.now(timezone.utc) - timedelta(seconds=1)})
    db_session.commit()
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401


@pytest.mark.security
def test_tokens_are_separate_from_api_tokens(client, db_session, documents):
    """A connector token opens nothing but /mcp, and an API token does not open /mcp."""
    from app.api.api_tokens import hash_token

    _, tokens, _ = connect(client, db_session)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    # require_login is a no-op in the test process, so look at the identity the API resolves.
    assert client.get("/api/files", headers=headers).json().get("files", []) == []
    db_session.add(ApiToken(owner_id=OWNER, name="t", token_hash=hash_token("de_x"), token_prefix="de_x"))
    db_session.commit()
    assert rpc(client, "de_x", "tools/list").status_code == 401


@pytest.mark.security
def test_no_token_is_stored_or_logged(client, db_session, documents, caplog):
    caplog.set_level("INFO")
    _, tokens, code = connect(client, db_session)
    call(client, tokens, "find_documents")
    grant = db_session.query(McpOAuthGrant).one()
    stored = " ".join(str(value) for value in vars(grant).values()) + caplog.text
    for secret in (tokens["access_token"], tokens["refresh_token"], code, "SECRET-TEXT"):
        assert secret not in stored


def test_user_disconnects(client, db_session, documents):
    _, tokens, _ = connect(client, db_session)
    grant_id = db_session.query(McpOAuthGrant.id).scalar()
    sign_in(client, db_session, MEMBER)
    assert "claude.ai</p>" not in client.get("/account/assistants").text
    url = f"/account/assistants/{grant_id}/revoke"
    assert client.post(url, data={"csrf_token": "csrf"}).status_code == 404
    sign_in(client, db_session, OWNER)
    page = client.get("/account/assistants").text
    assert url in page
    assert f"{BASE}/mcp" in page
    assert client.post(url, data={"csrf_token": "csrf"}, follow_redirects=False).status_code == 303
    client.cookies.clear()
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401


def test_client_revokes(client, db_session, documents):
    client_id, tokens, _ = connect(client, db_session)
    response = client.post(
        "/revoke", data={"client_id": client_id, "client_secret": "", "token": tokens["refresh_token"]}
    )
    assert response.status_code == 200, response.text
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401


# -- tools --------------------------------------------------------------------


def test_tools_say_whether_they_only_read(client, db_session, documents):
    _, tokens, _ = connect(client, db_session)
    tools = rpc(client, tokens["access_token"], "tools/list").json()["result"]["tools"]
    reading = {tool.__name__ for tool in (*mcp_tools.TOOLS, *mcp_actions.READ_TOOLS, *mcp_letters.READ_TOOLS)}
    sending = {tool.__name__ for tool in mcp_letters.SENDING_TOOLS}
    acting = {tool.__name__ for tool in (*mcp_actions.WRITE_TOOLS, *mcp_letters.WRITE_TOOLS)} | sending
    assert {tool["name"] for tool in tools if tool["annotations"]["readOnlyHint"]} == reading
    assert {tool["name"] for tool in tools if not tool["annotations"]["readOnlyHint"]} == acting
    assert {tool["name"] for tool in tools if tool["annotations"]["destructiveHint"]} == sending
    assert all(tool["description"] for tool in tools)


@pytest.mark.security
@pytest.mark.parametrize(("user", "visible"), [(OWNER, {1, 2, 3}), (MEMBER, {1, 3, 4}), (STRANGER, {5})])
def test_each_user_sees_only_their_documents(client, db_session, documents, user, visible):
    """Private documents of others and documents of another Tribe never appear."""
    _, tokens, _ = connect(client, db_session, user)
    assert ids(call(client, tokens, "find_documents")) == visible
    for file_id in range(1, 6):
        result = call(client, tokens, "get_document", document_id=file_id)
        assert (result == "Error executing tool get_document: Document not found") == (file_id not in visible), result


def test_filters_and_pages(client, db_session, documents):
    _, tokens, _ = connect(client, db_session)
    assert ids(call(client, tokens, "find_documents", date_to="2025-12-31")) == {1}
    assert ids(call(client, tokens, "find_documents", date_from="2026-01-01", date_to="2026-12-31")) == {2, 3}
    assert ids(call(client, tokens, "find_documents", sender="treasury")) == {2}
    assert ids(call(client, tokens, "find_documents", document_type="invoice", tag="WATER")) == {1, 3}
    first = call(client, tokens, "find_documents", limit=2)
    assert (first["total"], first["next_offset"], len(first["documents"])) == (3, 2, 2)
    second = call(client, tokens, "find_documents", limit=2, offset=2)
    assert second["next_offset"] is None
    assert ids(first) | ids(second) == {1, 2, 3}
    values = call(client, tokens, "list_values", field="sender")["values"]
    assert values == [{"value": "Water Works", "documents": 2}, {"value": "City Treasury", "documents": 1}]


def test_word_search_tries_spellings_then_some_words(client, db_session, documents, monkeypatch):
    calls = []

    def search(query, file_ids, *, matching_strategy="all", header_only=False):
        calls.append((query, matching_strategy))
        assert 4 not in file_ids and 5 not in file_ids
        return [(2, 0.9)] if matching_strategy == "last" else []

    monkeypatch.setattr(mcp_tools, "search_document_ids", search)
    monkeypatch.setattr(mcp_tools, "search_snippets", lambda q, ids, **k: {i: f"SNIPPET-{i}" for i in ids})
    _, tokens, _ = connect(client, db_session)
    result = call(client, tokens, "find_documents", query="Beispielstr. 5")
    assert result["queries"] == [{"query": "Beispielstr. 5", "match": "some_words", "documents": 1}]
    assert ids(result) == {2}
    assert result["documents"][0]["snippet"] == "SNIPPET-2"
    assert {query for query, strategy in calls if strategy == "all"} == {
        "Beispielstr 5",
        "Beispielstraße 5",
        "Beispiel str 5",
        "Beispiel straße 5",
    }
    monkeypatch.setattr(mcp_tools, "search_document_ids", lambda *a, **k: None)
    assert "does not answer" in call(client, tokens, "find_documents", query="water")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("water bill", ["water bill"]),
        ("Straße", ["Straße"]),
        ("Muster Str. 1a", ["Muster str 1a", "Muster straße 1a", "Musterstr 1a", "Musterstraße 1a"]),
    ],
)
def test_query_variants(query, expected):
    assert sorted(mcp_tools.query_variants(query)) == sorted(expected)


@pytest.mark.security
def test_overview_only_never_returns_contents(client, db_session, documents, monkeypatch):
    monkeypatch.setattr(mcp_tools, "search_document_ids", lambda q, i, **k: [(1, 1.0)])
    monkeypatch.setattr(mcp_tools, "search_snippets", lambda q, ids, **k: {1: "SECRET-TEXT-1"})
    _, tokens, _ = connect(client, db_session, access="overview")
    assert tokens["scope"] == "read tax:read"
    results = [
        call(client, tokens, "find_documents", query="water"),
        call(client, tokens, "get_document", document_id=1),
        call(client, tokens, "search_passages", question="water"),
        call(client, tokens, "find_in_documents", document_ids=[1], terms=["SECRET-TEXT-1"]),
    ]
    assert results[0]["documents"][0]["title"] == "Document 1"
    assert "text_withheld" in results[1]
    assert "overview only" in results[2] and "overview only" in results[3]
    assert "SECRET-TEXT" not in str(results) and "SUMMARY" not in str(results)


def test_text_comes_in_parts(client, db_session, documents):
    db_session.add(
        DocumentFact(file_id=1, kind="payment", label="Pay", due_date=datetime(2026, 5, 1).date(), status="open")
    )
    db_session.commit()
    _, tokens, _ = connect(client, db_session)
    first = call(client, tokens, "get_document", document_id=1, max_chars=10)
    rest = call(client, tokens, "get_document", document_id=1, text_offset=first["next_text_offset"])
    text = db_session.query(FileRecord.ocr_text).filter(FileRecord.id == 1).scalar()
    assert first["document_text"] + rest["document_text"] == text
    assert rest["next_text_offset"] is None
    assert first["summary"] == "SUMMARY-1"
    assert first["facts"][0]["due_date"] == "2026-05-01"
    assert first["tax_items"][0]["amount_cents"] == 12345


@pytest.mark.security
def test_ai_objection_is_respected(client, db_session, documents):
    """Own documents give the overview, documents of a person who objected disappear."""
    for user in (OWNER, MEMBER):
        db_session.add(UserProfile(user_id=user, ai_processing_enabled=False))
    db_session.commit()
    _, tokens, _ = connect(client, db_session)
    result = call(client, tokens, "find_documents")
    assert ids(result) == {1, 2}
    document = call(client, tokens, "get_document", document_id=1)
    assert "switched off" in document["text_withheld"]
    assert "SUMMARY" not in str(result) + str(document) and "SECRET-TEXT" not in str(document)


@pytest.mark.security
def test_passages_are_filtered_again(client, db_session, documents, monkeypatch):
    hits = [{"document_id": i, "text": f"PASSAGE-{i}"} for i in (1, 4, 5)]
    monkeypatch.setattr("app.api.knowledge._search_knowledge", lambda *a: {"results": hits})
    _, tokens, _ = connect(client, db_session)
    result = call(client, tokens, "search_passages", question="water")
    assert [passage["passage"] for passage in result["passages"]] == ["PASSAGE-1"]


@pytest.mark.security
def test_tax_items_belong_to_the_owner(client, db_session, documents):
    _, tokens, _ = connect(client, db_session)
    result = call(client, tokens, "list_tax_items", year=2025)
    assert [(item["category"], item["document"]["document_id"]) for item in result["items"]] == [("rental", 1)]
    _, tokens, _ = connect(client, db_session, MEMBER)
    assert call(client, tokens, "list_tax_items")["items"] == []


# -- protection levels (#1577) ------------------------------------------------


def set_level(db, file_id, level):
    db.get(FileRecord, file_id).protection_level = level
    db.commit()


@pytest.mark.security
@pytest.mark.parametrize("level", ["D2", None])
def test_sensitive_contents_need_their_own_release(client, db_session, documents, monkeypatch, level):
    """Level D2 and documents without a level: header data only, unless the user released these too."""
    set_level(db_session, 1, level)
    monkeypatch.setattr(mcp_tools, "search_document_ids", lambda q, i, **k: [(1, 1.0)])
    monkeypatch.setattr(mcp_tools, "search_snippets", lambda q, ids, **k: {1: "SECRET-TEXT-1"})
    hits = {"results": [{"document_id": 1, "text": "SECRET-TEXT-1"}]}
    monkeypatch.setattr("app.api.knowledge._search_knowledge", lambda *a: hits)
    _, tokens, _ = connect(client, db_session, access="full")
    results = [
        call(client, tokens, "find_documents", query="water"),
        call(client, tokens, "get_document", document_id=1),
        call(client, tokens, "search_passages", question="water"),
    ]
    assert results[0]["documents"][0]["title"] == "Document 1"
    assert results[1]["protection_level"] == level
    assert "text_withheld" in results[1]
    assert "SECRET-TEXT" not in str(results) and "SUMMARY" not in str(results)

    _, tokens, _ = connect(client, db_session, access="sensitive")
    assert "read_sensitive" in tokens["scope"].split()
    assert "SECRET-TEXT-1" in call(client, tokens, "get_document", document_id=1)["document_text"]


@pytest.mark.security
def test_level_e_does_not_exist_for_assistants(client, db_session, documents):
    set_level(db_session, 1, "E")
    _, tokens, _ = connect(client, db_session, access="sensitive")
    assert ids(call(client, tokens, "find_documents")) == {2, 3}
    assert isinstance(call(client, tokens, "get_document", document_id=1), str)
    assert call(client, tokens, "list_tax_items")["items"] == []


@pytest.mark.security
def test_connections_from_before_levels_read_unclassified_documents_only(client, db_session, documents):
    """They keep documents without a level, also after a refresh, but get no document classified as D2."""
    set_level(db_session, 1, None)
    set_level(db_session, 2, "D2")
    client_id, tokens, _ = connect(client, db_session)
    db_session.query(McpOAuthGrant).update({McpOAuthGrant.reads_unclassified: True})
    db_session.commit()
    tokens = refresh(client, client_id, tokens["refresh_token"]).json()
    assert "internal" not in tokens["scope"]
    assert "document_text" in call(client, tokens, "get_document", document_id=1)
    assert "text_withheld" in call(client, tokens, "get_document", document_id=2)


@pytest.mark.security
def test_internal_permission_cannot_be_requested(client, db_session, documents):
    client_id = register(client).json()["client_id"]
    sign_in(client, db_session, OWNER)
    response = decide(client, consent_value(start(client, client_id, scope="read internal:read_unclassified")))
    code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
    client.cookies.clear()
    assert token_request(client, client_id, code).json()["scope"] == "read"


# -- control over the search ---------------------------------------------------


def test_several_queries_and_match_modes(client, db_session, documents, monkeypatch):
    found = {("water", "all"): [1, 2], ("4711", "all"): [2], ("loose words", "last"): [3]}

    def search(query, file_ids, *, matching_strategy="all", header_only=False):
        return [(i, 0.5) for i in found.get((query, matching_strategy), []) if i in file_ids]

    monkeypatch.setattr(mcp_tools, "search_document_ids", search)
    _, tokens, _ = connect(client, db_session)
    result = call(client, tokens, "find_documents", query="water", or_queries=["4711", "loose words"])
    matched = {doc["document_id"]: doc["matched_queries"] for doc in result["documents"]}
    assert matched == {1: ["water"], 2: ["water", "4711"], 3: ["loose words"]}
    assert [query["match"] for query in result["queries"]] == ["all_words", "all_words", "some_words"]
    assert call(client, tokens, "find_documents", query="loose words", match="all")["total"] == 0
    assert ids(call(client, tokens, "find_documents", query="loose words", match="some")) == {3}
    senders = call(client, tokens, "list_values", field="sender", query="4711")["values"]
    assert senders == [{"value": "City Treasury", "documents": 1}]


def test_period_by_document_date_or_arrival(client, db_session, documents):
    _, tokens, _ = connect(client, db_session)
    period = {"date_from": "2026-03-01", "date_to": "2026-03-01"}
    assert ids(call(client, tokens, "find_documents", **period)) == set()
    assert ids(call(client, tokens, "find_documents", date_basis="received", **period)) == {1, 2, 3}


def test_large_result_sets_are_complete(monkeypatch, db_session):
    caller = mcp_tools.Caller(OWNER, [], None, None, db_session)
    monkeypatch.setattr(mcp_tools, "MAX_ID_HITS", 10)
    monkeypatch.setattr(mcp_tools, "search_document_ids", lambda q, i, **k: [(n, 1.0) for n in i[:10]])
    hits, extra = mcp_tools._text_hits(caller, ["x"], list(range(95)), "all", set())
    assert set(hits) == set(range(95)) and "incomplete" not in extra
    hits, extra = mcp_tools._text_hits(caller, ["x"], list(range(95)), "some", set())
    assert len(hits) == 10 and "incomplete" in extra


@pytest.mark.parametrize(
    ("term", "text", "matches"),
    [
        ("Beispielstr. 12", "Beispielstraße 12, Musterstadt", True),
        ("Beispielstraße 12", "BEISPIEL STRASSE\n12", True),
        ("Beispielstr. 12", "Beispielstr. 123", False),
        ("Beispielstr. 12", "Beispielstr. 14", False),
        ("Grünfelder Str. 7", "Gruenfelderstr. 7", False),
        ("Grünfelder Str. 7", "Gruenfelder Straße 7", True),
        ("12", "Nr. 123", False),
        ("K-4711/2", "Kunde K 4711 / 2", True),
        ("a.*b", "axxb", False),
    ],
)
def test_term_pattern(term, text, matches):
    assert bool(mcp_tools.term_pattern(term).search(text)) is matches


def test_term_without_words_has_no_pattern():
    assert mcp_tools.term_pattern("...") is None


@pytest.mark.security
def test_find_in_documents_shows_context_and_respects_access(client, db_session, documents):
    text = "Kunde 4711. Beispielstr. 12, Zeitraum 01.01.2025 - 31.12.2025. " + "y" * 300
    db_session.query(FileRecord).update({"ocr_text": text})
    db_session.query(FileRecord).filter(FileRecord.id == 3).update({"ocr_text": "nothing"})
    db_session.commit()
    _, tokens, _ = connect(client, db_session)
    result = call(
        client,
        tokens,
        "find_in_documents",
        document_ids=[1, 3, 4, 5, 999],
        terms=["Beispielstraße 12", "Zeitraum", "Beispielstr. 14"],
        context_chars=30,
    )
    assert ids(result) == {1}
    assert result["without_match"] == [3] and result["not_readable"] == [4, 5, 999]
    document = result["documents"][0]
    assert document["counts"] == {"Beispielstraße 12": 1, "Zeitraum": 1, "Beispielstr. 14": 0}
    assert "01.01.2025 - 31.12.2025" in document["passages"][1]["text"]
    assert "yyy" not in document["passages"][0]["text"]


@pytest.mark.parametrize("level", ["D2", None])
def test_withheld_text_cannot_be_probed(client, db_session, documents, monkeypatch, level):
    """Neither a search hit nor find_in_documents tells whether a word occurs in a text the assistant may not read."""
    db_session.query(FileRecord).update({"protection_level": "B", "ocr_text": "diagnosis"})
    db_session.query(FileRecord).filter(FileRecord.id == 2).update({"protection_level": level})
    db_session.commit()
    searched = []

    def search(query, file_ids, *, matching_strategy="all", header_only=False):
        searched.append((header_only, tuple(file_ids)))
        return [] if header_only else [(file_id, 1.0) for file_id in file_ids]

    monkeypatch.setattr(mcp_tools, "search_document_ids", search)
    _, tokens, _ = connect(client, db_session)
    assert ids(call(client, tokens, "find_documents", query="diagnosis")) == {1, 3}
    assert {file_ids for header_only, file_ids in searched if header_only} == {(2,)}
    assert all(2 not in file_ids for header_only, file_ids in searched if not header_only)
    searched.clear()
    senders = call(client, tokens, "list_values", field="tag", query="diagnosis")["values"]
    assert {value["documents"] for value in senders} == {2}
    assert all(2 not in file_ids for header_only, file_ids in searched if not header_only)
    result = call(client, tokens, "find_in_documents", document_ids=[1, 2], terms=["diagnosis", "absent"])
    assert ids(result) == {1} and result["not_readable"] == [2]


@pytest.fixture()
def kept(monkeypatch):
    """Keep search results in memory instead of Redis."""
    store = {}
    monkeypatch.setattr(mcp_tools, "cache_get", lambda key: json.loads(store[key]) if key in store else None)
    monkeypatch.setattr(mcp_tools, "cache_set", lambda key, value, ttl: store.update({key: json.dumps(value)}))
    return store


@pytest.mark.parametrize("filters", [{"query": "water"}, {}])
def test_pages_do_not_overlap_when_the_order_changes(client, db_session, documents, monkeypatch, kept, filters):
    """The search service may rank differently a second later, and documents arrive or disappear in between."""
    answers = [[1, 2, 3], [3, 1, 2], [2, 3, 1]]
    monkeypatch.setattr(mcp_tools, "query_variants", lambda query: [query])
    monkeypatch.setattr(
        mcp_tools, "search_document_ids", lambda q, i, **k: [(n, 1 - p / 10) for p, n in enumerate(answers.pop(0))]
    )
    monkeypatch.setattr(mcp_tools, "search_snippets", lambda q, ids, **k: {})
    _, tokens, _ = connect(client, db_session)
    seen, offset = [], 0
    while offset is not None:
        page = call(client, tokens, "find_documents", limit=1, offset=offset, **filters)
        assert page["total"] == 3
        seen += [doc["document_id"] for doc in page["documents"]]
        offset = page["next_offset"]
        db_session.query(FileRecord).filter(FileRecord.id == 3).update({"created_at": datetime(2030, 1, 1)})
        db_session.commit()
    assert len(seen) == 3 and set(seen) == {1, 2, 3}


@pytest.mark.security
def test_kept_results_check_access_again(client, db_session, documents, kept):
    _, tokens, _ = connect(client, db_session)
    first = call(client, tokens, "find_documents", limit=1, sort="oldest")
    assert first["total"] == 3
    db_session.query(FileRecord).filter(FileRecord.id == 3).update({"is_private": True})
    db_session.commit()
    rest = call(client, tokens, "find_documents", limit=5, sort="oldest", offset=1)
    assert 3 not in ids(rest) and rest["next_offset"] is None
    assert not any("SECRET" in value or "SUMMARY" in value for value in kept.values())
    _, other, _ = connect(client, db_session, STRANGER)
    assert ids(call(client, other, "find_documents", limit=5, sort="oldest", offset=0)) == {5}


def test_too_many_searches_at_once_are_refused(client, db_session, documents, monkeypatch):
    monkeypatch.setattr(mcp_tools, "SCAN_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(mcp_tools, "_SCAN_SLOTS", threading.BoundedSemaphore(1))
    _, tokens, _ = connect(client, db_session)
    with mcp_tools._scan_slot():
        assert "Too many searches" in call(client, tokens, "find_documents")
        assert "Too many searches" in call(client, tokens, "list_values", field="sender")
        assert call(client, tokens, "get_document", document_id=1)["document_id"] == 1
    assert call(client, tokens, "find_documents")["total"] == 3


def test_id_search_asks_for_snippets_only_for_the_page(monkeypatch):
    """Cutting snippets for every match overloaded the search service."""
    asked = []

    class Index:
        def search(self, query, options):
            asked.append(options)
            return {"hits": [{"file_id": 7, "_rankingScore": 0.5, "_formatted": {"ocr_text": "a\n b"}}]}

    monkeypatch.setattr(meilisearch_client, "get_meilisearch_client", lambda **k: object())
    monkeypatch.setattr(meilisearch_client, "_get_or_create_index", lambda c: Index())
    assert meilisearch_client.search_document_ids("x", [7, 8]) == [(7, 0.5)]
    assert meilisearch_client.search_snippets("x", [7]) == {7: "a b"}
    assert "attributesToCrop" not in asked[0]
    assert asked[1]["limit"] == 1
    meilisearch_client.search_document_ids("x", [7], header_only=True)
    assert "attributesToSearchOn" not in asked[0]
    assert "ocr_text" not in asked[2]["attributesToSearchOn"]


# -- a real client -------------------------------------------------------------


def test_real_mcp_client_signs_in_and_works(client, db_session, documents):
    """The official MCP client discovers the server, registers, asks for consent, gets tokens and calls a tool."""
    import asyncio

    import httpx2
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

    class Store:
        tokens = info = None

        async def get_tokens(self):
            return self.tokens

        async def set_tokens(self, tokens):
            self.tokens = tokens

        async def get_client_info(self):
            return self.info

        async def set_client_info(self, info):
            self.info = info

    sign_in(client, db_session, OWNER)
    answer = {}

    async def open_browser(url):
        page = client.get(url, follow_redirects=False)
        target = decide(client, consent_value(page.headers["location"])).headers["location"]
        answer.update({key: values[0] for key, values in parse_qs(urlsplit(target).query).items()})

    async def callback():
        return AuthorizationCodeResult(**answer)

    async def run():
        metadata = OAuthClientMetadata(redirect_uris=[CALLBACK], client_name="Real", token_endpoint_auth_method="none")
        auth = OAuthClientProvider(f"{BASE}/mcp", metadata, Store(), open_browser, callback)
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), auth=auth) as http:
            async with Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as assistant:
                tools = {tool.name for tool in (await assistant.list_tools()).tools}
                result = await assistant.call_tool("find_documents", {"sender": "treasury"})
        return tools, result

    tools, result = asyncio.run(run())
    assert tools >= {tool.__name__ for tool in mcp_tools.TOOLS}
    assert ids(result.structured_content) == {2}
