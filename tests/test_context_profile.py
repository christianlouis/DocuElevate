"""Context profile for agents (#1579): validation, encryption, per-user API and the Kontext.md mirror."""

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import IntegrationDirection, IntegrationType, UserContextProfile, UserIntegration
from app.utils.context_profile import (
    ContextProfileError,
    apply_update,
    checked_ics_url,
    public_view,
    render_context_markdown,
    stored_ics_url,
)

PUBLIC = "https://calendar.example.com/private-token/basic.ics"


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """Treat calendar.example.com as public and everything else by the real rules, without DNS."""
    from app.utils import context_profile

    def fake(host: str) -> bool:
        return host != "calendar.example.com"

    monkeypatch.setattr(context_profile, "is_private_ip", fake)


class TestValidation:
    def test_webcal_becomes_https(self):
        assert checked_ics_url("webcal://calendar.example.com/a.ics") == "https://calendar.example.com/a.ics"

    @pytest.mark.parametrize(
        "bad",
        ["http://127.0.0.1/a.ics", "https://10.0.0.5/cal.ics", "https://intranet.local/c.ics", "ftp://x/a", "nope", ""],
    )
    def test_private_or_odd_addresses_are_refused(self, bad):
        with pytest.raises(ContextProfileError):
            checked_ics_url(bad)

    def test_unknown_reimbursement_and_long_notes_are_refused(self):
        profile = UserContextProfile(owner_id="a")
        with pytest.raises(ContextProfileError):
            apply_update(profile, {"employer_reimburses": ["bonus"]})
        with pytest.raises(ContextProfileError):
            apply_update(profile, {"notes_for_agents": "x" * 2001})
        with pytest.raises(ContextProfileError):
            apply_update(profile, {"objects": [{"name": "A", "kind": "castle"}]})


def test_address_is_encrypted_at_rest(db_session: Session):
    profile = UserContextProfile(owner_id="alice")
    apply_update(profile, {"calendar_ics_url": PUBLIC})
    db_session.add(profile)
    db_session.commit()
    raw = db_session.query(UserContextProfile).one().calendar_ics_url
    assert raw and PUBLIC not in raw and "private-token" not in raw
    assert stored_ics_url(profile) == PUBLIC
    apply_update(profile, {"calendar_ics_url": ""})
    assert profile.calendar_ics_url is None


def test_markdown_mirror_has_no_calendar_address():
    profile = UserContextProfile(owner_id="alice")
    apply_update(
        profile,
        {
            "calendar_ics_url": PUBLIC,
            "employer": "Muster GmbH",
            "employer_reimburses": ["meals", "travel"],
            "has_business": True,
            "business_profit_method": "euer",
            "notes_for_agents": "Fotos sind Betriebsausgaben.",
        },
    )
    objects = [{"name": "Wohnung | Süd", "address": "Hauptstr. 1", "kind": "rental"}]
    text = render_context_markdown(public_view(profile) | {"objects": objects})
    assert "private-token" not in text and "calendar.example.com" not in text
    assert "Kalender hinterlegt: ja" in text
    assert "Fahrtkosten, Verpflegung" in text and "EÜR" in text
    assert "| Wohnung / Süd | Hauptstr. 1 | Vermietung |" in text
    assert "Fotos sind Betriebsausgaben." in text


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
    monkeypatch.setattr("app.api.account_context.get_current_owner_id", lambda request: user)


@pytest.fixture
def no_queue():
    with patch("app.tasks.agent_sidecar.deliver_context_file.delay") as delay:
        yield delay


def test_api_roundtrip_never_returns_the_address(client: TestClient, monkeypatch, no_queue):
    _login(monkeypatch, "alice")
    assert client.get("/api/account/context").json()["calendar_configured"] is False
    saved = client.put(
        "/api/account/context",
        json={"calendar_ics_url": "webcal://calendar.example.com/private-token/basic.ics", "employer": "Muster GmbH"},
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["calendar_configured"] is True and body["employer"] == "Muster GmbH"
    assert "private-token" not in json.dumps(body)
    assert "private-token" not in client.get("/api/account/context").text
    no_queue.assert_called_with("alice")
    # A later change without the address keeps it.
    assert client.put("/api/account/context", json={"has_business": True}).json()["calendar_configured"] is True


def test_api_refuses_private_calendar(client: TestClient, monkeypatch, no_queue):
    _login(monkeypatch, "alice")
    resp = client.put("/api/account/context", json={"calendar_ics_url": "http://192.168.1.10/cal.ics"})
    assert resp.status_code == 422
    assert client.get("/api/account/context").json()["calendar_configured"] is False


def test_other_user_cannot_read_the_profile(client: TestClient, monkeypatch, no_queue):
    _login(monkeypatch, "alice")
    client.put("/api/account/context", json={"employer": "Muster GmbH", "calendar_ics_url": PUBLIC})
    _login(monkeypatch, "bob")
    other = client.get("/api/account/context").json()
    assert other["employer"] is None and other["calendar_configured"] is False


def test_account_page_renders(client: TestClient, monkeypatch):
    _login(monkeypatch, "alice")
    page = client.get("/account/context")
    assert page.status_code == 200 and 'x-data="contextProfile()"' in page.text


def test_context_file_goes_to_companion_destinations_only(db_session: Session):
    from app.tasks.agent_sidecar import deliver_context_file

    profile = UserContextProfile(owner_id="alice")
    apply_update(profile, {"calendar_ics_url": PUBLIC, "employer": "Muster GmbH"})
    db_session.add(profile)

    def dest(owner: str, sidecar: bool) -> UserIntegration:
        row = UserIntegration(
            owner_id=owner,
            direction=IntegrationDirection.DESTINATION,
            integration_type=IntegrationType.DROPBOX,
            name=f"{owner}-{sidecar}",
            config=json.dumps({"folder": "/Archiv/{Eingangsjahr}", "agent_sidecar": sidecar}),
            credentials=None,
            is_active=True,
        )
        db_session.add(row)
        return row

    dest("alice", True)
    dest("alice", False)
    dest("bob", True)
    db_session.commit()
    handler = MagicMock(return_value={"status": "Completed"})
    seen: list[tuple[str, str]] = []

    def capture(path, cfg, creds, task_id):
        seen.append((cfg["folder"], open(path, encoding="utf-8").read()))
        return handler()

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    with (
        patch("app.tasks.agent_sidecar.SessionLocal", factory),
        patch.dict("app.tasks.upload_to_user_integration._UPLOAD_HANDLERS", {IntegrationType.DROPBOX: capture}),
        patch("app.tasks.agent_sidecar.find_blocked_integration_host", return_value=None),
    ):
        result = deliver_context_file.__wrapped__("alice")
    assert result["written"] == 1
    assert seen[0][0] == "/Archiv/_index"
    assert "Muster GmbH" in seen[0][1] and "calendar.example.com" not in seen[0][1]
