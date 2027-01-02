"""Saving several settings at once goes through its real route, and no route hides another one."""

import base64
import json
import re
from unittest.mock import patch

import pytest
from itsdangerous import TimestampSigner

from app.models import ApplicationSettings

_SESSION_SECRET = "test_secret_key_for_testing_must_be_at_least_32_characters_long"
_ADMIN = {"id": "admin", "sub": "admin", "email": "admin@example.com", "is_admin": True}
_URL = "/api/settings/bulk-update"


def _sign_in(client, **changes) -> None:
    data = base64.b64encode(json.dumps({"user": {**_ADMIN, **changes}}).encode()).decode("utf-8")
    client.cookies.set("session", TimestampSigner(_SESSION_SECRET).sign(data).decode("utf-8"))


def _stored(db_session, key: str) -> str | None:
    db_session.expire_all()
    return db_session.query(ApplicationSettings.value).filter(ApplicationSettings.key == key).scalar()


@pytest.mark.integration
def test_several_settings_are_saved_at_once(client, db_session):
    _sign_in(client)
    with patch("app.api.settings.notify_settings_updated"):
        response = client.post(
            _URL,
            json=[
                {"key": "social_auth_apple_team_id", "value": "TEAM123456"},
                {"key": "social_auth_apple_enabled", "value": "true"},
            ],
        )
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True
    assert _stored(db_session, "social_auth_apple_team_id") == "TEAM123456"
    assert _stored(db_session, "social_auth_apple_enabled") == "true"


@pytest.mark.integration
def test_a_refused_setting_does_not_stop_the_others(client, db_session):
    _sign_in(client)
    with patch("app.api.settings.notify_settings_updated"):
        body = client.post(
            _URL,
            json=[
                {"key": "no_such_setting", "value": "x"},
                {"key": "social_auth_apple_enabled", "value": "perhaps"},
                {"key": "social_auth_apple_team_id", "value": "TEAM123456"},
            ],
        ).json()
    assert body["success"] is False
    assert [error["key"] for error in body["errors"]] == ["no_such_setting", "social_auth_apple_enabled"]
    assert [done["key"] for done in body["updated"]] == ["social_auth_apple_team_id"]
    assert _stored(db_session, "no_such_setting") is None


@pytest.mark.integration
def test_an_ordinary_user_cannot_save_settings_at_once(client, db_session):
    _sign_in(client, is_admin=False)
    response = client.post(_URL, json=[{"key": "social_auth_apple_team_id", "value": "TEAM123456"}])
    assert response.status_code == 403
    assert _stored(db_session, "social_auth_apple_team_id") is None


@pytest.mark.integration
def test_ocr_languages_can_be_installed(client):
    _sign_in(client)
    with patch("app.utils.ocr_language_manager.ensure_ocr_languages_from_settings", return_value={}) as install:
        assert client.post("/api/settings/install-ocr-languages").status_code == 200
    install.assert_called_once()


@pytest.mark.unit
def test_no_route_is_hidden_by_an_earlier_one_with_a_placeholder():
    """FastAPI takes the first match, so "/x/{key}" must not come before "/x/fixed"."""
    from app.main import app

    paths = [(path, set(methods)) for path, methods in app.openapi()["paths"].items()]
    hidden = []
    for position, (path, methods) in enumerate(paths):
        example = re.sub(r"\{[^}]*\}", "1", path)
        for earlier, earlier_methods in paths[:position]:
            pattern = re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(earlier))
            if "{" in earlier and methods & earlier_methods and re.fullmatch(pattern, example):
                hidden.append(f"{path} behind {earlier}")
    assert not hidden
