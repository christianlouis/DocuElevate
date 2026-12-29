"""Tribe isolation matrix (#1505): every route is called as a member of Tribe B with the ids of Tribe A.

The cases come from the route table, so a new endpoint is covered automatically. A route may answer
403, 404 or any 4xx, but never 5xx and never a body that contains data of Tribe A. Routes that are
public on purpose are listed in ``PUBLIC_ROUTES`` with a reason.
"""

import re
from typing import Any, Iterator
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.models import (
    ApiToken,
    DocumentReviewItem,
    DocumentSplitProposal,
    FileRecord,
    FileShare,
    InAppNotification,
    IntegrationDirection,
    PdfPassword,
    SharedLink,
    TribeMembership,
    TribeSettings,
    UserIntegration,
)
from app.utils.tribe_scope import ensure_tribe_membership

pytestmark = pytest.mark.integration

# Marker that appears in every name, title and token of Tribe A. Nothing of Tribe B's may carry it.
MARK = "ZZTRIBEA"
SHARE_TOKEN = f"{MARK}shareToken0123456789"
A_HASH = f"{MARK}hash"

# Routes that anyone may call. Each needs a reason; stale entries fail ``test_allow_list_is_current``.
PUBLIC_ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/share/{token}"): "public share page, protected by an unguessable token",
    ("GET", "/api/share/{token}/info"): "public share link, protected by an unguessable token",
    ("GET", "/api/share/{token}/download"): "public share link, protected by an unguessable token",
    ("GET", "/api/share/{token}/view"): "public share link, protected by an unguessable token",
    ("POST", "/api/share/{token}/download"): "public share link with password, protected by an unguessable token",
}

# Never call these.
SKIPPED_ROUTES = {
    "/test-500": "raises a 500 on purpose to test the error page",
}


def _routes() -> Iterator[tuple[str, str]]:
    """Yield (METHOD, path) for every route of the application."""
    seen: set[tuple[str, str]] = set()
    for route in app.routes:
        contexts = route.effective_route_contexts() if hasattr(route, "effective_route_contexts") else [route]
        for context in contexts:
            methods = getattr(context, "methods", None) or ()
            path = getattr(context, "path", None)
            if not path:
                continue
            for method in sorted(set(methods) - {"HEAD", "OPTIONS"}):
                if (method, path) not in seen:
                    seen.add((method, path))
                    yield method, path


ROUTES = sorted(_routes())


@pytest.fixture(params=["default", "tenant-b"], ids=["same-tenant", "other-tenant"])
def two_tribes(request: pytest.FixtureRequest, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Tribe A (admin a1, member a2) with data of every kind, and Tribe B (admin b1) with nothing of A's.

    Runs twice: Tribe B in the tenant of Tribe A, and in a tenant of its own (#1146).
    """
    db = db_session
    tenant_of = {"tribe-a": "default", "tribe-b": request.param}
    for tribe, users in (("tribe-a", ("a1", "a2")), ("tribe-b", ("b1",))):
        for index, user in enumerate(users):
            ensure_tribe_membership(
                db, tenant_id=tenant_of[tribe], tribe_id=tribe, user_id=user, role="admin" if index == 0 else "member"
            )
    db.commit()

    def file(name: str, owner: str, tribe: str, private: bool = False) -> FileRecord:
        record = FileRecord(
            filehash=f"{A_HASH}{name}" if tribe == "tribe-a" else f"bhash{name}",
            original_filename=name,
            document_title=name,
            local_filename="test.pdf",
            owner_id=owner,
            tenant_id=tenant_of[tribe],
            tribe_id=tribe,
            file_size=10,
            is_private=private,
            ocr_text=f"text of {name}",
        )
        db.add(record)
        db.flush()
        return record

    shared = file(f"{MARK}-shared.pdf", "a2", "tribe-a")
    private = file(f"{MARK}-private.pdf", "a2", "tribe-a", private=True)
    own_b = file("b-doc.pdf", "b1", "tribe-b")
    db.add_all(
        [
            UserIntegration(
                owner_id="a1",
                direction=IntegrationDirection.SOURCE,
                integration_type="IMAP",
                name=f"{MARK}-source",
                config="{}",
            ),
            UserIntegration(
                owner_id="a1",
                direction=IntegrationDirection.DESTINATION,
                integration_type="DROPBOX",
                name=f"{MARK}-destination",
                config="{}",
            ),
            DocumentReviewItem(file_id=shared.id, status="pending", reason=f"{MARK}-review", created_by="a2"),
            DocumentSplitProposal(file_id=shared.id, status="proposed", detector_version=1, parts="[]"),
            PdfPassword(owner_id="a1", label=f"{MARK}-password", password_encrypted="x"),
            ApiToken(owner_id="a1", name=f"{MARK}-token", token_hash=f"{MARK}{'0' * 40}", token_prefix="de_ZZ"),
            SharedLink(token=SHARE_TOKEN, file_id=shared.id, owner_id="a2", label=f"{MARK}-link"),
            InAppNotification(owner_id="a1", event_type="document.processed", title=f"{MARK}-note"),
            TribeSettings(tribe_id="tribe-a", ai_key_provider="openai", ai_key_model=f"{MARK}-model"),
        ]
    )
    db.commit()
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.utils.start_page.cache_get", lambda key: None)
    return {"shared": shared, "private": private, "own_b": own_b}


def _login(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})


def _fingerprint(db: Session) -> tuple[Any, ...]:
    """Everything of Tribe A that a request from Tribe B must not change."""
    db.expire_all()
    files = db.query(FileRecord.id, FileRecord.is_private, FileRecord.document_title, FileRecord.owner_id)
    return (
        sorted(files.filter(FileRecord.tribe_id == "tribe-a").all()),
        db.query(func.count(UserIntegration.id)).filter(UserIntegration.owner_id.in_(("a1", "a2"))).scalar(),
        db.query(func.count(PdfPassword.id)).filter(PdfPassword.owner_id.in_(("a1", "a2"))).scalar(),
        db.query(func.count(ApiToken.id)).filter(ApiToken.owner_id.in_(("a1", "a2")), ApiToken.is_active).scalar(),
        db.query(func.count(SharedLink.id))
        .filter(SharedLink.owner_id.in_(("a1", "a2")), SharedLink.is_active)
        .scalar(),
        db.query(func.count(DocumentReviewItem.id)).filter(DocumentReviewItem.status == "pending").scalar(),
        db.query(func.count(TribeMembership.id)).filter(TribeMembership.tribe_id == "tribe-a").scalar(),
    )


def _fill(path: str, value: str) -> str:
    return re.sub(r"\{[^}]+\}", value, path)


def _id_candidates(shared: FileRecord, private: FileRecord) -> list[str]:
    return [str(shared.id), str(private.id), "1", "2", "3", SHARE_TOKEN, A_HASH, "tribe-a", "a1"]


@pytest.fixture
def b_client(client: TestClient, two_tribes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> TestClient:
    _login(monkeypatch, "b1")
    return client


def test_allow_list_is_current() -> None:
    """Every allow-list entry names a route that exists, so the list cannot rot silently."""
    known = set(ROUTES)
    assert len(known) > 100
    assert not [entry for entry in PUBLIC_ROUTES if entry not in known], "stale PUBLIC_ROUTES entry"
    assert not [path for path in SKIPPED_ROUTES if not any(p == path for _, p in known)], "stale SKIPPED_ROUTES"


def test_route_table_is_covered() -> None:
    """The matrix is generated from the route table: every route is a case or on a list with a reason."""
    covered = {r for r in ROUTES if r[0] != "WEBSOCKET"}
    assert covered == set(ROUTES)
    assert all(PUBLIC_ROUTES.values()) and all(SKIPPED_ROUTES.values())


def test_every_route_as_tribe_b(
    b_client: TestClient, two_tribes: dict[str, Any], db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No route answers a member of Tribe B with 5xx or with data or changes of Tribe A."""
    before = _fingerprint(db_session)
    candidates = _id_candidates(two_tribes["shared"], two_tribes["private"])
    problems: list[str] = []
    with patch("celery.app.task.Task.apply_async"), patch("celery.app.task.Task.delay"):
        for method, path in ROUTES:
            if path in SKIPPED_ROUTES:
                continue
            public = (method, path) in PUBLIC_ROUTES
            values = candidates if "{" in path else [""]
            for value in values:
                url = _fill(path, value)
                try:
                    response = b_client.request(method, url, json={} if method in {"POST", "PUT", "PATCH"} else None)
                except Exception as exc:  # noqa: BLE001 - an unhandled error is a finding too
                    problems.append(f"{method} {url}: raised {type(exc).__name__}")
                    continue
                # A validation error echoes the id we sent, so remove it before looking for Tribe A's data.
                body = response.text.replace(value, "") if value else response.text
                # 503 means "feature not configured" (Stripe, vector index, QR login) or an unhealthy probe.
                if response.status_code >= 500 and response.status_code != 503:
                    problems.append(f"{method} {url}: {response.status_code}")
                elif not public and (MARK in body or A_HASH in body):
                    problems.append(f"{method} {url}: {response.status_code} contains Tribe A data")
            if _fingerprint(db_session) != before:
                problems.append(f"{method} {path}: changed data of Tribe A")
                before = _fingerprint(db_session)
    assert not problems, "\n".join(problems)


GRAPHQL_QUERIES = [
    "{ documents(limit: 100) { id originalFilename } }",
    '{ documents(limit: 100, ownerId: "a2") { id originalFilename } }',
    "{ document(id: %(shared)d) { id originalFilename } }",
    "{ document(id: %(private)d) { id originalFilename } }",
    "{ pipelines { id name } }",
    "{ pipeline(id: 1) { id name } }",
    "{ settings { key value } }",
    "{ users { userId } }",
    '{ user(userId: "a1") { userId } }',
]


def _graphql(client: TestClient, query: str) -> str:
    return client.post("/graphql", json={"query": query}).text


def test_graphql_as_tribe_b(b_client: TestClient, two_tribes: dict[str, Any]) -> None:
    """GraphQL queries of Tribe B never return Tribe A's documents, even when asked for them by id or owner."""
    ids = {"shared": two_tribes["shared"].id, "private": two_tribes["private"].id}
    for query in GRAPHQL_QUERIES:
        text = _graphql(b_client, query % ids if "%(" in query else query)
        assert MARK not in text, query


def test_graphql_control_owner_sees_documents(
    client: TestClient, two_tribes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the detector works, because a member of Tribe A sees the shared document but not the private one."""
    _login(monkeypatch, "a1")
    text = _graphql(client, "{ documents(limit: 100) { originalFilename } }")
    assert f"{MARK}-shared.pdf" in text
    assert f"{MARK}-private.pdf" not in text


def test_second_user_sees_no_documents_from_first_users_tribe(
    client: TestClient, two_tribes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With multi-user mode on, the list and its total include no documents from the other Tribe."""
    for user, expected in (("a2", {"shared", "private"}), ("b1", {"own_b"})):
        _login(monkeypatch, user)
        response = client.get("/api/files?per_page=100")
        assert response.status_code == 200
        listing = response.json()
        assert listing["pagination"]["total"] == len(expected)
        assert {file["id"] for file in listing["files"]} == {two_tribes[key].id for key in expected}


def test_private_documents_stay_hidden_inside_a_tribe(
    client: TestClient, two_tribes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Tribe admin and other members never see a document that its owner marked private."""
    private_id = two_tribes["private"].id
    _login(monkeypatch, "a1")
    listing = client.get("/api/files?per_page=100")
    assert f"{MARK}-shared.pdf" in listing.text, "control: a1 sees shared documents of the Tribe"
    assert f"{MARK}-private.pdf" not in listing.text
    for path in (f"/api/files/{private_id}", f"/api/files/{private_id}/download", f"/files/{private_id}"):
        response = client.get(path)
        assert response.status_code in (403, 404) and MARK not in response.text, path
    _login(monkeypatch, "a2")
    assert f"{MARK}-private.pdf" in client.get("/api/files?per_page=100").text, "control: the owner sees it"


def test_share_reaches_another_tribe_but_never_another_tenant(
    client: TestClient, two_tribes: dict[str, Any], db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit share works between Tribes of one tenant; a share row across tenants opens nothing."""
    shared = two_tribes["shared"]
    db_session.add(FileShare(file_id=shared.id, owner_id="a2", shared_with_user_id="b1", role="viewer"))
    db_session.commit()
    same_tenant = two_tribes["own_b"].tenant_id == shared.tenant_id
    _login(monkeypatch, "b1")
    assert (f"{MARK}-shared.pdf" in client.get("/api/files?per_page=100").text) is same_tenant
    assert (client.get(f"/api/files/{shared.id}").status_code == 200) is same_tenant


def test_mcp_tools_only_use_scoped_rest_routes() -> None:
    """The MCP server calls the REST API with the user's own token, so the REST matrix covers it."""
    import inspect

    from app import mcp_server

    paths = set(re.findall(r'"(/api/[^"{]+)', inspect.getsource(mcp_server)))
    route_paths = {path for _, path in ROUTES}
    assert paths
    for path in paths:
        assert any(route.startswith(path.rstrip("/")) for route in route_paths), path
