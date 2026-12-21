"""Admin page for one account (#1407): /admin/users/{id} and its API."""

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from itsdangerous import TimestampSigner

from app.models import (
    ApiToken,
    AuditLog,
    FileProcessingStep,
    FileRecord,
    LocalUser,
    UserIntegration,
    UserProfile,
    UserSession,
)

_SESSION_SECRET = "test_secret_key_for_testing_must_be_at_least_32_characters_long"
_ADMIN = {"id": "admin", "sub": "admin", "email": "admin@example.com", "is_admin": True}
_USER = {"id": "u2", "sub": "u2", "email": "u2@example.com", "is_admin": False}
_TEMPLATES = Path(__file__).resolve().parent.parent / "frontend" / "templates"


def _cookie(user: dict) -> str:
    data = base64.b64encode(json.dumps({"user": user}).encode()).decode("utf-8")
    return TimestampSigner(_SESSION_SECRET).sign(data).decode("utf-8")


def _file(db, owner: str, name: str, **kwargs) -> FileRecord:
    record = FileRecord(
        owner_id=owner,
        filehash=f"h-{owner}-{name}",
        original_filename=name,
        local_filename=f"/tmp/{name}",
        file_size=2048,
        mime_type="application/pdf",
        **kwargs,
    )
    db.add(record)
    db.commit()
    return record


@pytest.fixture()
def account(db_session):
    """A local account with documents, an integration, a session, a token and an audit entry."""
    now = datetime.now(timezone.utc)
    db_session.add(LocalUser(email="julia@example.com", username="julia", hashed_password="x", is_active=True))
    db_session.add(UserProfile(user_id="julia@example.com", display_name="Julia", subscription_tier="starter"))
    _file(db_session, "julia@example.com", "Arztbrief_geheim.pdf", is_private=True, ai_metadata='{"title": "x"}')
    failed = _file(db_session, "julia@example.com", "Rechnung.pdf")
    undelivered = _file(db_session, "julia@example.com", "Vertrag.pdf")
    _file(db_session, "someone-else", "Fremd.pdf")
    db_session.add(FileProcessingStep(file_id=failed.id, step_name="process_with_ocr", status="failure"))
    db_session.add(FileProcessingStep(file_id=undelivered.id, step_name="upload_to_dropbox", status="failure"))
    db_session.add(
        UserIntegration(
            owner_id="julia@example.com",
            direction="DESTINATION",
            integration_type="DROPBOX",
            name="Julias Dropbox",
            config='{"folder": "/Geheimer-Ordner"}',
            credentials="encrypted-secret-value",
            is_active=True,
            last_error="401",
        )
    )
    db_session.add(
        UserSession(
            session_token="session-token-secret",
            user_id="julia@example.com",
            device_info="Firefox on macOS",
            created_at=now - timedelta(days=1),
            last_active_at=now,
            expires_at=now + timedelta(days=10),
        )
    )
    db_session.add(
        ApiToken(owner_id="julia@example.com", name="Scanner", token_hash="hash-secret-value", token_prefix="de_ab12")
    )
    db_session.add(AuditLog(user="julia@example.com", action="login", details='{"secret": "audit-detail"}'))
    db_session.commit()
    return "julia@example.com"


@pytest.mark.unit
def test_page_renders_numbers_but_no_document_names(client, account):
    client.cookies.set("session", _cookie(_ADMIN))
    response = client.get(f"/admin/users/{account}")
    assert response.status_code == 200
    text = response.text
    assert "Julia" in text
    assert "Julias Dropbox" in text
    assert "Firefox on macOS" in text
    assert "de_ab12" in text
    # Never document names, integration config, credentials, session tokens, token hashes or audit details.
    for secret in (
        "Arztbrief_geheim",
        "Rechnung.pdf",
        "Geheimer-Ordner",
        "encrypted-secret-value",
        "session-token-secret",
        "hash-secret-value",
        "audit-detail",
    ):
        assert secret not in text


@pytest.mark.unit
def test_api_counts_documents_by_state(client, account):
    client.cookies.set("session", _cookie(_ADMIN))
    data = client.get("/api/admin/users/detail", params={"user_id": account}).json()
    docs = data["documents"]
    assert docs["total"] == 3
    assert docs["private"] == 1
    assert docs["failed"] == 1
    assert docs["delivery_incomplete"] == 1
    assert docs["ai_processed_in_period"] == 1
    assert docs["storage_bytes"] == 3 * 2048
    assert data["sign_in_method"] == "local"
    assert data["integrations"][0]["health"] == "error"
    assert "config" not in data["integrations"][0]
    assert data["tokens"][0]["prefix"] == "de_ab12"
    assert "token_hash" not in json.dumps(data)


@pytest.mark.unit
def test_oauth_account_without_local_login_renders(client, db_session):
    now = datetime.now(timezone.utc)
    db_session.add(
        UserSession(
            session_token="t-oauth",
            user_id="oidc|12345",
            created_at=now,
            last_active_at=now,
            expires_at=now + timedelta(days=1),
        )
    )
    db_session.commit()
    client.cookies.set("session", _cookie(_ADMIN))
    response = client.get("/admin/users/oidc%7C12345")
    assert response.status_code == 200
    assert "Single sign-on (OAuth)" in response.text


@pytest.mark.unit
def test_unknown_account_is_not_found(client):
    client.cookies.set("session", _cookie(_ADMIN))
    assert client.get("/admin/users/nobody@example.com").status_code == 404
    assert client.get("/api/admin/users/detail", params={"user_id": "nobody@example.com"}).status_code == 404


@pytest.mark.unit
def test_other_user_gets_neither_page_nor_data_nor_actions(client, account, db_session):
    client.cookies.set("session", _cookie(_USER))
    page = client.get(f"/admin/users/{account}", follow_redirects=False)
    assert page.status_code == 302
    assert client.get("/api/admin/users/detail", params={"user_id": account}).status_code == 403
    session_id = db_session.query(UserSession).first().id
    token_id = db_session.query(ApiToken).first().id
    assert client.post(f"/api/admin/users/sessions/{session_id}/revoke").status_code == 403
    assert client.post(f"/api/admin/users/tokens/{token_id}/revoke").status_code == 403
    db_session.expire_all()
    assert db_session.get(UserSession, session_id).is_revoked is False
    assert db_session.get(ApiToken, token_id).is_active is True


@pytest.mark.unit
def test_admin_revokes_session_and_token_with_audit_entry(client, account, db_session):
    client.cookies.set("session", _cookie(_ADMIN))
    session_id = db_session.query(UserSession).first().id
    token_id = db_session.query(ApiToken).first().id
    assert client.post(f"/api/admin/users/sessions/{session_id}/revoke").json()["user_id"] == account
    assert client.post(f"/api/admin/users/tokens/{token_id}/revoke").json()["user_id"] == account
    db_session.expire_all()
    assert db_session.get(UserSession, session_id).is_revoked is True
    assert db_session.get(ApiToken, token_id).is_active is False
    actions = {row.action for row in db_session.query(AuditLog).filter(AuditLog.resource_id == account)}
    assert {"admin.session_revoked", "admin.api_token_revoked"} <= actions
    # A second revoke finds nothing to revoke.
    assert client.post(f"/api/admin/users/tokens/{token_id}/revoke").status_code == 404


@pytest.mark.unit
def test_user_list_and_overview_link_to_the_account_page():
    for name in ("admin_users.html", "admin/overview.html"):
        assert "/admin/users/${encodeURIComponent(" in (_TEMPLATES / name).read_text(encoding="utf-8")
