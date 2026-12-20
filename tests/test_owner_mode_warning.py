"""Single-user warnings are based on sign-ins and actual Tribe membership."""

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ApplicationSettings, AuditLog, UserSession
from app.utils.owner_mode import owner_mode_warning
from app.utils.tribe_scope import ensure_tribe_membership

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def admin_login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "admin", "is_admin": True})


def _status(client: TestClient) -> str:
    response = client.get("/admin/status", follow_redirects=False)
    assert response.status_code == 200
    return response.text


def _session(owner: str, token: str) -> UserSession:
    return UserSession(user_id=owner, session_token=token, expires_at=datetime.now(timezone.utc) + timedelta(days=1))


@pytest.mark.parametrize("evidence", ["sessions", "logins", "members"])
def test_startup_and_status_warn_after_database_override(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
    evidence: str,
) -> None:
    """The startup check runs after persisted settings override the environment."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    db_session.add(ApplicationSettings(key="multi_user_enabled", value="false"))
    for owner in ("synthetic-first", "synthetic-second"):
        if evidence == "sessions":
            db_session.add(_session(owner, f"secret-{owner}"))
        elif evidence == "logins":
            db_session.add(AuditLog(action="login", user=owner, resource_type="session"))
        else:
            ensure_tribe_membership(db_session, tenant_id="default", tribe_id="synthetic-tribe", user_id=owner)
    db_session.commit()

    with caplog.at_level(logging.WARNING, logger="app.main"):
        client = request.getfixturevalue("client")  # Start the app only after seeding the database.
    warnings = [record.message for record in caplog.records if "MULTI_USER_ENABLED is false" in record.message]
    assert len(warnings) == 1
    for output in (warnings[0], _status(client)):
        assert "Anyone who signs in can see all documents" in output
        assert "synthetic-" not in output


def test_status_rechecks_distinct_identities_on_refresh(
    db_session: Session, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple devices, aliases, failed attempts and single-member Tribes do not trigger a warning."""
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    db_session.add_all(
        [
            _session("subject", "device-one"),
            _session("subject", "device-two"),
            AuditLog(user="first@example.test", action="login"),
            AuditLog(user="first@example.test", action="login"),
            AuditLog(user="other@example.test", action="login.failure"),
            AuditLog(user="unknown", action="login"),
        ]
    )
    for user in ("one", "two"):
        ensure_tribe_membership(db_session, tenant_id="default", tribe_id=f"tribe-{user}", user_id=user)
    db_session.commit()
    assert owner_mode_warning() is None
    assert "Multi-user mode is off" not in _status(client)

    previous = _session("second-subject", "device-three")
    previous.is_revoked = True
    db_session.add(previous)
    db_session.commit()
    assert "Anyone who signs in can see all documents" in _status(client)

    monkeypatch.setattr(settings, "multi_user_enabled", True)
    with patch("app.database.SessionLocal") as factory:
        assert owner_mode_warning() is None
        factory.assert_not_called()
    assert "Multi-user mode is off" not in _status(client)


def test_non_admin_cannot_run_or_see_check(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "member", "is_admin": False})
    with patch("app.views.status.owner_mode_warning") as check:
        response = client.get("/admin/status", follow_redirects=False)
    assert response.status_code == 302
    check.assert_not_called()


def test_check_failure_exposes_no_database_details(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    with patch("app.database.SessionLocal", side_effect=SQLAlchemyError("sensitive query")):
        assert owner_mode_warning() == "unavailable"
    with patch("app.views.status.owner_mode_warning", return_value="unavailable"):
        page = _status(client)
    assert "could not check sign-ins and Tribe membership" in page
    assert "sensitive query" not in page
