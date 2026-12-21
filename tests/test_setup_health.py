"""Health of sources and destinations on the setup overview (#1412)."""

import base64
import json
from datetime import datetime, timezone

import pytest
from itsdangerous import TimestampSigner

from app.models import UserImapAccount, UserIntegration
from app.utils.setup_health import setup_health
from app.views.main_nav import SETUP_HOME_PATH

_SESSION_SECRET = "test_secret_key_for_testing_must_be_at_least_32_characters_long"


def _cookie(user: dict) -> str:
    data = base64.b64encode(json.dumps({"user": user}).encode()).decode("utf-8")
    return TimestampSigner(_SESSION_SECRET).sign(data).decode("utf-8")


def _integration(db, owner: str, direction: str, **kwargs) -> None:
    kwargs.setdefault("is_active", True)
    db.add(UserIntegration(owner_id=owner, direction=direction, integration_type="DROPBOX", name="x", **kwargs))
    db.commit()


@pytest.fixture()
def setup_rows(db_session):
    _integration(db_session, "anna", "SOURCE")
    _integration(db_session, "anna", "DESTINATION")
    _integration(db_session, "anna", "DESTINATION", last_error="401 Unauthorized")
    _integration(db_session, "anna", "DESTINATION", paused_at=datetime.now(timezone.utc))
    _integration(db_session, "anna", "DESTINATION", is_active=False, last_error="old")  # off, not counted as attention
    _integration(db_session, "ben", "SOURCE", last_error="boom")
    db_session.add(UserImapAccount(owner_id="anna", name="Post", host="imap.example.com", username="a", password="x"))
    db_session.commit()
    return db_session


@pytest.mark.unit
def test_counts_own_integrations_and_those_needing_attention(setup_rows):
    health = setup_health(setup_rows, "anna")
    assert health["sources"] == {"count": 1, "attention": 0, "href": "/integrations#sources"}
    assert health["destinations"]["count"] == 4
    assert health["destinations"]["attention"] == 2
    assert health["imap"]["count"] == 1


@pytest.mark.unit
def test_other_owner_is_not_counted(setup_rows):
    assert setup_health(setup_rows, "ben")["sources"] == {"count": 1, "attention": 1, "href": "/integrations#sources"}
    assert setup_health(setup_rows, "ben")["destinations"]["count"] == 0
    assert all(v["count"] == 0 for v in setup_health(setup_rows, None).values())


@pytest.mark.unit
def test_setup_overview_shows_health_and_links_to_the_section(client, setup_rows):
    client.cookies.set("session", _cookie({"id": "anna", "sub": "anna", "email": "anna@example.com"}))
    text = client.get(SETUP_HOME_PATH).text
    assert 'href="/integrations#destinations"' in text
    assert "2 need attention" in text
    assert "4 set up" in text


@pytest.mark.unit
def test_integrations_page_has_the_section_anchors(client):
    text = client.get("/integrations").text
    assert 'id="sources"' in text
    assert 'id="destinations"' in text
