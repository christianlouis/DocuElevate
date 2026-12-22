"""A Tribe admin connects the app for a member without a login (#1626)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app import auth
from app.config import settings
from app.models import (
    ApiToken,
    AuditLog,
    LocalUser,
    MobileDevice,
    QRLoginChallenge,
    TribeInvitation,
    TribeMembership,
    UserProfile,
)
from app.services.member_app_login import may_connect
from app.utils import session_manager
from app.utils.session_manager import claim_qr_challenge, create_qr_challenge
from app.utils.token_scopes import APP, SCOPES, token_allows
from tests.test_tribes_api import _shared_tribe

JULIA = "julia@example.com"
APP_ONLY = [APP]


@pytest.fixture
def session():
    """The browser of the Tribe admin."""
    data: dict = {"user": {"sub": "admin", "name": "Christian"}}
    real = auth.get_current_user  # the phone goes through the real token check
    with (
        patch.object(auth, "get_current_user", side_effect=lambda request: data.get("user") or real(request)),
        patch("starlette.requests.Request.session", new_callable=lambda: property(lambda self: data)),
        patch("starlette.requests.Request.base_url", "https://docs.example.com/"),
        patch.object(settings, "auth_enabled", True),
        patch.object(settings, "multi_user_enabled", True),
        patch.object(settings, "qr_login_enabled", True),
    ):
        yield data


@pytest.fixture
def tribe(db_session):
    tribe = _shared_tribe(db_session)
    db_session.add_all(
        [UserProfile(user_id="admin", display_name="Christian"), UserProfile(user_id=JULIA, display_name="Julia")]
    )
    db_session.commit()
    return tribe


@pytest.fixture
def julia(db_session, tribe) -> str:
    """Address of the member's app endpoints."""
    member = TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe.id, user_id=JULIA, role="member")
    db_session.add(member)
    db_session.commit()
    return f"/api/tribes/{tribe.id}/members/{member.id}"


def _connect(client, julia: str, phone: str = "iPhone") -> dict:
    code = client.post(f"{julia}/app-login")
    assert code.status_code == 201, code.text
    assert code.json()["qr_payload"].startswith("https://docs.example.com/qr-login?token=")
    claimed = client.post(
        "/api/qr-auth/claim", json={"challenge_token": code.json()["challenge_token"], "device_name": phone}
    )
    assert claimed.status_code == 200, claimed.text
    return {**claimed.json(), "challenge_id": code.json()["challenge_id"]}


@pytest.mark.integration
class TestConnect:
    def test_phone_is_signed_in_as_the_member(self, client, session, db_session, julia):
        result = _connect(client, julia)
        assert result["owner_id"] == JULIA
        assert "connected_by" not in result

        status = client.get(f"/api/qr-auth/challenge/{result['challenge_id']}/status")
        assert status.json()["status"] == "claimed"
        assert [d["device_name"] for d in client.get(f"{julia}/devices").json()] == ["iPhone"]

        session.clear()
        phone = {"Authorization": f"Bearer {result['token']}"}
        assert client.get("/api/mobile/whoami", headers=phone).json()["owner_id"] == JULIA
        assert client.get("/api/files", headers=phone).status_code == 200

    def test_phone_cannot_reach_settings_tokens_or_the_tribe(self, client, session, db_session, tribe, julia):
        token = _connect(client, julia)["token"]
        session.clear()
        phone = {"Authorization": f"Bearer {token}"}
        # Valid for every route below, so that the refusal comes from the scope and not from the validation.
        body = {
            "invitee_id": "x@example.com",
            "name": "x",
            "device_name": "x",
            "subscription_tier": "free",
            "billing_cycle": "monthly",
            "confirmation": "DELETE",
        }
        for method, path in (
            ("GET", "/api/settings/"),
            ("GET", "/api/profile"),
            ("PATCH", "/api/profile"),
            ("GET", "/api/api-tokens/"),
            ("POST", "/api/api-tokens/"),
            ("POST", "/api/mobile/generate-token"),
            ("POST", "/api/qr-auth/challenge"),
            ("GET", f"/api/tribes/{tribe.id}/members"),
            ("POST", f"/api/tribes/{tribe.id}/invitations"),
            ("GET", "/api/integrations/"),
            ("DELETE", "/api/account"),
            ("POST", "/api/onboarding/plan"),
        ):
            response = client.request(method, path, headers=phone, json=body if method != "GET" else None)
            assert response.status_code in (401, 403), f"{method} {path}: {response.status_code}"

    def test_phone_gets_no_data_from_graphql(self, client, session, julia):
        token = _connect(client, julia)["token"]
        session.clear()
        phone = {"Authorization": f"Bearer {token}"}
        for query in ("documents { id }", "document(id: 1) { id }", "settings { __typename }", "users { userId }"):
            answer = client.post("/graphql", headers=phone, json={"query": f"{{ {query} }}"}).json()
            assert answer.get("errors"), query
            assert not any((answer.get("data") or {}).values()), query

    def test_code_works_once(self, client, session, julia):
        code = client.post(f"{julia}/app-login").json()
        body = {"challenge_token": code["challenge_token"], "device_name": "iPhone"}
        assert client.post("/api/qr-auth/claim", json=body).status_code == 200
        assert client.post("/api/qr-auth/claim", json=body).status_code == 400
        assert 0 < code["ttl_seconds"] <= 120

    def test_two_phones_at_the_same_moment(self, db_session):
        """Both saw the code as unused; only one gets a token."""
        challenge = create_qr_challenge(db_session, "admin")
        seen = QRLoginChallenge(id=challenge.id, user_id="admin", expires_at=challenge.expires_at)
        assert claim_qr_challenge(db_session, challenge.challenge_token) is not None
        with patch.object(session_manager, "validate_qr_challenge", return_value=seen):
            assert claim_qr_challenge(db_session, challenge.challenge_token) is None
        assert db_session.query(ApiToken).count() == 1

    def test_audit_and_notice_mail(self, client, session, db_session, julia):
        db_session.query(UserProfile).filter_by(user_id=JULIA).update({"preferred_language": "de"})
        db_session.commit()
        with (
            patch.object(settings, "email_host", "smtp.example.com"),
            patch("app.database.SessionLocal") as factory,
            patch("app.utils.local_auth._smtp_send") as mail,
        ):
            factory.return_value.__enter__.return_value = db_session
            _connect(client, julia, phone="<b>iPhone</b>")
        subject, html_body, plain_body, recipient = mail.call_args.args
        assert recipient == JULIA
        assert "Handy" in subject
        assert "Christian" in plain_body and "<b>iPhone</b>" in plain_body
        assert "<b>iPhone</b>" not in html_body

        created = db_session.query(AuditLog).filter_by(action="member_app_login_created").one()
        assert (created.user, created.resource_id) == ("admin", JULIA)
        claimed = db_session.query(AuditLog).filter_by(action="qr_login_claimed").one()
        assert claimed.user == JULIA and "admin" in str(claimed.details)

    def test_disconnect_signs_the_phone_out_and_stops_pushes(self, client, session, db_session, julia):
        first, second = _connect(client, julia, "Alt"), _connect(client, julia, "Neu")
        db_session.add(MobileDevice(owner_id=JULIA, platform="ios", push_token="ExponentPushToken[x]", is_active=True))
        db_session.commit()

        assert client.delete(f"{julia}/devices/{first['token_id']}").status_code == 200
        assert db_session.query(MobileDevice).filter_by(is_active=True).count() == 1
        assert client.delete(f"{julia}/devices/{second['token_id']}").status_code == 200
        assert db_session.query(MobileDevice).filter_by(is_active=True).count() == 0
        assert client.get(f"{julia}/devices").json() == []
        assert client.delete(f"{julia}/devices/{second['token_id']}").status_code == 404

        session.clear()
        for phone in (first, second):
            headers = {"Authorization": f"Bearer {phone['token']}"}
            assert client.get("/api/mobile/whoami", headers=headers).status_code == 401


@pytest.mark.integration
class TestWhoMayConnect:
    def test_other_people_may_not(self, client, session, db_session, tribe, julia):
        db_session.add_all(
            [
                TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe.id, user_id="emma", role="member"),
                TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe.id, user_id="scan", role="routing_manager"),
            ]
        )
        db_session.commit()
        token_id = _connect(client, julia)["token_id"]
        for user, expected in (("emma", 403), ("scan", 403), (JULIA, 403), ("admin-of-another-tribe", 404)):
            session["user"] = {"sub": user}
            assert client.post(f"{julia}/app-login").status_code == expected, user
            assert client.get(f"{julia}/devices").status_code == expected, user
            assert client.delete(f"{julia}/devices/{token_id}").status_code == expected, user

    def test_not_for_members_who_can_sign_in(self, client, session, db_session, julia):
        db_session.add(LocalUser(email=JULIA, username="julia", hashed_password="x", is_active=True))
        db_session.commit()
        assert client.post(f"{julia}/app-login").status_code == 409

    def test_not_for_oneself(self, db_session, tribe, julia):
        assert may_connect(db_session, "admin", tribe.id, JULIA)
        assert not may_connect(db_session, "admin", tribe.id, "admin")

    def test_right_is_checked_again_when_the_phone_scans(self, client, session, db_session, tribe, julia):
        code = client.post(f"{julia}/app-login").json()
        db_session.query(TribeMembership).filter_by(tribe_id=tribe.id, user_id="admin").update({"role": "member"})
        db_session.commit()
        claim = client.post("/api/qr-auth/claim", json={"challenge_token": code["challenge_token"]})
        assert claim.status_code == 400
        assert db_session.query(ApiToken).count() == 0

    def test_admin_does_not_see_phones_the_member_connected(self, client, session, db_session, julia):
        challenge = create_qr_challenge(db_session, JULIA)
        own = claim_qr_challenge(db_session, challenge.challenge_token, device_name="Eigenes")
        assert client.get(f"{julia}/devices").json() == []
        assert client.delete(f"{julia}/devices/{own['token_id']}").status_code == 404


@pytest.mark.unit
def test_app_scope() -> None:
    assert APP not in SCOPES, "nobody may choose it when creating a token"
    for method, path in (
        ("GET", "/api/files/7/preview"),
        ("GET", "/api/review-queue/"),
        ("POST", "/api/attention/items/3/answer"),
        ("POST", "/api/ui-upload"),
        ("PATCH", "/api/files/7/metadata"),
    ):
        assert token_allows(APP_ONLY, method, path), path
    for method, path in (
        ("DELETE", "/api/files/7"),
        ("POST", "/api/files/7/share"),
        ("GET", "/api/knowledge/documents/7"),
        ("POST", "/api/review-queue/bulk-resolve"),
        ("GET", "/account/profile"),
    ):
        assert not token_allows(APP_ONLY, method, path), path


@pytest.mark.integration
def test_own_phone_keeps_all_rights(client, session, db_session) -> None:
    code = client.post("/api/qr-auth/challenge").json()
    client.post("/api/qr-auth/claim", json={"challenge_token": code["challenge_token"]})
    token = db_session.query(ApiToken).one()
    assert (token.owner_id, json.loads(token.scopes)) == ("admin", ["*"])


@pytest.mark.integration
def test_app_learns_who_invited(client, session, db_session, tribe, julia) -> None:
    session["user"] = {"sub": JULIA}
    assert client.get("/api/onboarding/status").json()["invited_to"] == tribe.name
    session["user"] = {"sub": "admin"}
    assert client.get("/api/onboarding/status").json()["invited_to"] is None
    db_session.add(
        TribeInvitation(
            tenant_id=tribe.tenant_id,
            tribe_id=tribe.id,
            invitee_id="admin",
            token_hash="t" * 64,
            invited_by="x",
            accepted_by="admin",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
    )
    db_session.commit()
    assert client.get("/api/onboarding/status").json()["invited_to"] == tribe.name
