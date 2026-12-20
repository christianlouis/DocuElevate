"""Tests for the admin-only, scoped document statistics page."""

import base64
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, TribeMembership
from app.utils.session_manager import create_session, revoke_session
from app.utils.tribe_scope import ensure_personal_scope

_PATH = "/admin/statistics"
_ADMIN = {"sub": "alice", "preferred_username": "display-name", "is_admin": True}


@pytest.fixture(autouse=True)
def stats_cache() -> Iterator[Mock]:
    """Keep JSON round trips real without contacting Redis."""
    data: dict[str, str] = {}
    redis = Mock()
    redis.get.side_effect = data.get
    redis.setex.side_effect = lambda key, ttl, value: data.update({key: value})
    with patch("app.utils.cache._get_redis", return_value=redis):
        yield redis


def _file(year: int, metadata: str | None, embedding: str | None = "[0.5]", **fields: object) -> FileRecord:
    return FileRecord(
        filehash="hidden-hash",
        original_filename="2023-10-01_hidden-original.pdf",
        local_filename="/tmp/hidden-local.pdf",
        file_size=1,
        ocr_text="hidden-text",
        created_at=datetime(year, 1, 1, tzinfo=timezone.utc),
        ai_metadata=metadata,
        embedding=embedding,
        **fields,
    )


@pytest.mark.security
@pytest.mark.parametrize("user", [None, {"sub": "bob", "is_admin": False}])
def test_statistics_denies_non_admin_before_cache(client: TestClient, user: dict | None) -> None:
    """Neither an anonymous visitor nor a second, regular user can read counts."""
    with patch("app.auth.get_current_user", return_value=user), patch("app.utils.document_statistics.cache_get") as get:
        response = client.get(_PATH, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/"
    get.assert_not_called()


@pytest.mark.security
def test_revoked_admin_cannot_read_cached_statistics(client: TestClient, db_session: Session) -> None:
    """A signed cookie must stop working when the server-side session is revoked."""
    session = create_session(db_session, _ADMIN["sub"])
    data = json.dumps({"user": _ADMIN, "_session_token": session.session_token}).encode()
    cookie = TimestampSigner(settings.session_secret).sign(base64.b64encode(data)).decode()
    client.cookies.set("session", cookie)
    assert client.get(_PATH, follow_redirects=False).status_code == 200
    assert revoke_session(db_session, session.id, _ADMIN["sub"])
    with patch("app.utils.document_statistics.cache_get") as get:
        response = client.get(_PATH, follow_redirects=False)
    assert response.status_code == 302
    get.assert_not_called()


@pytest.mark.unit
def test_empty_statistics(client: TestClient) -> None:
    """An empty archive has zero coverage counts and the requested comparison years."""
    with patch("app.auth.get_current_user", return_value=_ADMIN):
        response = client.get(_PATH)
    assert response.status_code == 200
    stats = response.context["stats"]
    assert stats["total"] == stats["embedding_missing_percent"] == 0
    assert stats["years"] == [{"year": year, "intake": 0, "documents": 0} for year in range(2026, 2022, -1)]


@pytest.mark.unit
def test_statistics_groups_dates_and_caches_only_counts(
    client: TestClient, db_session: Session, stats_cache: Mock
) -> None:
    """Count duplicate records, distinguish intake and document dates and never return document content."""
    db_session.add_all(
        [
            _file(2026, '{"filename":"2023-10-01_hidden-title.pdf"}', None),
            _file(2026, '{"filename":"2023-10-01_hidden-copy.pdf"}', "[]", is_duplicate=True),
            _file(2025, '{"filename":"2023-10-02_hidden-other.pdf"}'),
            _file(2025, '{"filename":" 1984-02-29_hidden-old.pdf "}'),
            _file(2026, '{"filename":"2026-02-29_hidden-invalid.pdf"}', "null"),
            _file(2026, '{"filename_before_date_check":"2023-10-01_hidden-before.pdf"}'),
            _file(2026, '{"filename":"2023-10-010_hidden-invalid.pdf"}'),
            _file(2026, "broken", " \t"),
            _file(2026, None),
            _file(2026, " \n"),
        ]
    )
    db_session.commit()
    queries: list[str] = []

    def record_query(conn: object, cursor: object, statement: str, *args: object) -> None:
        if "FROM files " in statement:
            queries.append(statement)

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", record_query)
    try:
        with (
            patch("app.auth.get_current_user", return_value=_ADMIN),
            patch.object(settings, "multi_user_enabled", False),
        ):
            first = client.get(_PATH)
            second = client.get(_PATH)
    finally:
        event.remove(engine, "before_cursor_execute", record_query)

    assert first.status_code == second.status_code == 200
    assert len(queries) == 1 and "GROUP BY" in queries[0]
    stats = first.context["stats"]
    assert second.context["stats"] == stats
    assert stats["total"] == 10
    assert stats["without_date"] == 6
    assert stats["without_metadata"] == 2
    assert stats["without_embedding"] == 4
    assert stats["embedding_missing_percent"] == 40
    assert stats["placeholder"] == 2
    assert stats["years"] == [
        {"year": 2026, "intake": 8, "documents": 0},
        {"year": 2025, "intake": 2, "documents": 0},
        {"year": 2024, "intake": 0, "documents": 0},
        {"year": 2023, "intake": 0, "documents": 3},
        {"year": 1984, "intake": 0, "documents": 1},
    ]
    assert 'id="adminSidebarNav"' in first.text
    assert f'href="{_PATH}"' in first.text
    assert "2023-10-01" in first.text and "1984" in first.text and "40.00%" in first.text
    assert "hidden-" not in first.text
    writes = [call.args for call in stats_cache.setex.call_args_list if "admin:statistics:" in call.args[0]]
    assert len(writes) == 1
    _, ttl, payload = writes[0]
    assert ttl == 60
    assert json.loads(payload) == stats
    assert "hidden-" not in payload


@pytest.mark.security
def test_statistics_separates_admins_and_tribes(client: TestClient, db_session: Session) -> None:
    """A warm cache cannot disclose private, cross-Tribe or cross-tenant counts."""
    tenant, alice = ensure_personal_scope(db_session, "alice")
    _, bob = ensure_personal_scope(db_session, "bob")
    other_tenant, other = ensure_personal_scope(db_session, "carol", "other")
    membership = TribeMembership(tenant_id=tenant, tribe_id=bob, user_id="alice", role="member")
    db_session.add_all(
        [
            membership,
            _file(2025, None, owner_id="alice", tenant_id=tenant, tribe_id=alice, is_private=True),
            _file(2026, '{"filename":"2023-10-01_hidden.pdf"}', owner_id="bob", tenant_id=tenant, tribe_id=bob),
            _file(1999, None, owner_id="bob", tenant_id=tenant, tribe_id=bob, is_private=True),
            _file(1998, None, owner_id="carol", tenant_id=other_tenant, tribe_id=other),
        ]
    )
    db_session.commit()

    def counts(user: dict) -> dict:
        with patch("app.auth.get_current_user", return_value=user):
            response = client.get(_PATH)
        assert response.status_code == 200
        return response.context["stats"]

    with patch.object(settings, "multi_user_enabled", True):
        first = counts(_ADMIN)
        second = counts({"sub": "bob", "is_admin": True})
        db_session.delete(membership)
        db_session.commit()
        after_removal = counts(_ADMIN)
    assert first["total"] == second["total"] == 2
    assert first["placeholder"] == 1
    assert [row["year"] for row in first["years"]] == [2026, 2025, 2024, 2023]
    assert second["years"][-1] == {"year": 1999, "intake": 1, "documents": 0}
    assert after_removal["total"] == 1
    assert after_removal["placeholder"] == 0
