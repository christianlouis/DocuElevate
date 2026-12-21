"""Privacy matrix inside one Tribe (#1147): every route is called by other members with a private document's ids.

The Tribe isolation matrix (#1505) proves that Tribe B never sees Tribe A. This matrix proves the second
boundary: inside Tribe A, a document its owner marked private is invisible to the Tribe admin and to every
other member, on every route. The cases come from the route table, so a new endpoint is covered automatically.
A route may answer 403, 404 or any 4xx, but never 5xx and never a body that contains the private document.
"""

from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    DocumentMergeProposal,
    DocumentReviewItem,
    DocumentSplitProposal,
    FileRecord,
    InAppNotification,
    SharedLink,
)
from app.utils.tribe_scope import ensure_tribe_membership
from tests.test_tribe_isolation_matrix import GRAPHQL_QUERIES, PUBLIC_ROUTES, ROUTES, SKIPPED_ROUTES, _fill, _graphql

pytestmark = pytest.mark.integration

# Marker in every name, title, text, hash and token of the private document. Nothing else carries it.
PMARK = "ZZPRIVATEDOC"
PRIVATE_TOKEN = f"{PMARK}shareToken0123456789"
PRIVATE_HASH = f"{PMARK}hash"


@pytest.fixture
def one_tribe(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Tribe A: admin a1, owner a2, member a3. a2 owns one shared and one private document."""
    db = db_session
    for user, role in (("a1", "admin"), ("a2", "member"), ("a3", "member")):
        ensure_tribe_membership(db, tenant_id="default", tribe_id="tribe-a", user_id=user, role=role)
    db.commit()

    def file(name: str, private: bool) -> FileRecord:
        record = FileRecord(
            filehash=PRIVATE_HASH if private else f"hash-{name}",
            original_filename=name,
            document_title=name,
            local_filename="test.pdf",
            owner_id="a2",
            tenant_id="default",
            tribe_id="tribe-a",
            file_size=10,
            is_private=private,
            ocr_text=f"text of {name}",
            ai_metadata=f'{{"title": "{name}", "sender": "{name}"}}',
        )
        db.add(record)
        db.flush()
        return record

    shared = file("tribe-shared.pdf", private=False)
    private = file(f"{PMARK}-arztbrief.pdf", private=True)
    db.add_all(
        [
            DocumentReviewItem(file_id=private.id, status="pending", reason=f"{PMARK}-review", created_by="a2"),
            DocumentSplitProposal(file_id=private.id, status="proposed", detector_version=1, parts="[]"),
            DocumentMergeProposal(
                owner_id="a2",
                first_file_id=private.id,
                merge_key=f"{private.id},{shared.id}",
                file_ids=f"[{private.id}, {shared.id}]",
                status="proposed",
                merger_version=1,
            ),
            SharedLink(token=PRIVATE_TOKEN, file_id=private.id, owner_id="a2", label=f"{PMARK}-link"),
            InAppNotification(owner_id="a2", event_type="document.processed", title=f"{PMARK}-note"),
        ]
    )
    db.commit()
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.utils.start_page.cache_get", lambda key: None)
    return {"shared": shared, "private": private}


def _login(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})


def _fingerprint(db: Session, private_id: int) -> tuple[Any, ...]:
    """Everything about the private document that another member's request must not change."""
    db.expire_all()
    record = db.get(FileRecord, private_id)
    links = db.query(SharedLink.id).filter(SharedLink.file_id == private_id, SharedLink.is_active).count()
    reviews = db.query(DocumentReviewItem.status).filter(DocumentReviewItem.file_id == private_id).all()
    merges = db.query(DocumentMergeProposal.status).filter(DocumentMergeProposal.first_file_id == private_id).all()
    return (
        record.is_private,
        record.owner_id,
        record.tribe_id,
        record.document_title,
        record.local_filename,
        links,
        sorted(reviews),
        sorted(merges),
    )


@pytest.mark.parametrize("viewer", ["a1", "a3"])
def test_every_route_as_other_tribe_member(
    client: TestClient,
    one_tribe: dict[str, Any],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    viewer: str,
) -> None:
    """No route shows the Tribe admin or another member a private document, its text, link or review."""
    _login(monkeypatch, viewer)
    private_id = one_tribe["private"].id
    before = _fingerprint(db_session, private_id)
    candidates = [str(private_id), PRIVATE_TOKEN, PRIVATE_HASH, "a2"]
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
                    response = client.request(method, url, json={} if method in {"POST", "PUT", "PATCH"} else None)
                except Exception as exc:  # noqa: BLE001 - an unhandled error is a finding too
                    problems.append(f"{method} {url}: raised {type(exc).__name__}")
                    continue
                body = response.text.replace(value, "") if value else response.text
                if response.status_code >= 500 and response.status_code != 503:
                    problems.append(f"{method} {url}: {response.status_code}")
                elif not public and PMARK in body:
                    problems.append(f"{method} {url}: {response.status_code} shows the private document")
            if _fingerprint(db_session, private_id) != before:
                problems.append(f"{method} {path}: changed the private document")
                before = _fingerprint(db_session, private_id)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("viewer", ["a1", "a3"])
def test_graphql_as_other_tribe_member(
    client: TestClient, one_tribe: dict[str, Any], monkeypatch: pytest.MonkeyPatch, viewer: str
) -> None:
    """GraphQL never returns the private document to another member, even when asked by id or owner."""
    _login(monkeypatch, viewer)
    ids = {"shared": one_tribe["shared"].id, "private": one_tribe["private"].id}
    for query in GRAPHQL_QUERIES:
        text = _graphql(client, (query % ids if "%(" in query else query).replace('"a1"', '"a2"'))
        assert PMARK not in text, query


def test_control_owner_sees_private_document(
    client: TestClient, one_tribe: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: the detector works, because the owner sees the private document and a1 sees the shared one."""
    _login(monkeypatch, "a2")
    assert PMARK in client.get("/api/files?per_page=100").text
    _login(monkeypatch, "a1")
    listing = client.get("/api/files?per_page=100").text
    assert "tribe-shared.pdf" in listing and PMARK not in listing
