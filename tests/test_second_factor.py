"""Passkeys, authenticator codes and recovery codes of local accounts (#1710)."""

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware
from starlette.testclient import TestClient
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from app.api.account_security import router as security_router
from app.api.admin_users import _require_admin
from app.api.admin_users import router as admin_users_router
from app.auth import auth
from app.config import settings
from app.database import get_db
from app.models import (
    ApiToken,
    AuditLog,
    LocalUser,
    LocalUserPasskey,
    LocalUserRecoveryCode,
    LocalUserTotp,
    LoginTicket,
    UserProfile,
    UserSession,
)
from app.services import login_tickets, passkeys, second_factor
from app.utils.local_auth import hash_password
from app.views.account import router as account_pages
from app.views.login_steps import router as steps_router

MAIL = "chris@example.com"
OTHER = "other@example.com"
PASSWORD = "correct horse battery"
SITE = "https://docs.example.com"
START = "/upload"


class Authenticator:
    """A device with one passkey: makes and signs answers the way a browser hands them over."""

    def __init__(self, origin: str = SITE, rp_id: str = "docs.example.com") -> None:
        self.origin, self.rp_id = origin, rp_id
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = hashlib.sha256(str(id(self)).encode() + str(time.time_ns()).encode()).digest()
        self.handle = ""
        self.count = 0
        self.verified = True

    def _flags(self, extra: int = 0) -> bytes:
        return bytes([0x01 | (0x04 if self.verified else 0) | extra])

    def _client_data(self, kind: str, challenge: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin, "crossOrigin": False}).encode()

    def _answer(self, **response: bytes) -> dict:
        encoded = {key: bytes_to_base64url(value) for key, value in response.items()}
        credential_id = bytes_to_base64url(self.credential_id)
        return {
            "id": credential_id,
            "rawId": credential_id,
            "type": "public-key",
            "response": encoded,
            "clientExtensionResults": {},
        }

    def create(self, options: dict) -> dict:
        self.handle = options["user"]["id"]
        numbers = self.key.public_key().public_numbers()
        public = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
        data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + self._flags(0x40)
            + self.count.to_bytes(4, "big")
            + bytes(16)
            + len(self.credential_id).to_bytes(2, "big")
            + self.credential_id
            + public
        )
        return self._answer(
            clientDataJSON=self._client_data("webauthn.create", options["challenge"]),
            attestationObject=cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data}),
        )

    def get(self, options: dict) -> dict:
        self.count += 1
        data = hashlib.sha256(self.rp_id.encode()).digest() + self._flags() + self.count.to_bytes(4, "big")
        client = self._client_data("webauthn.get", options["challenge"])
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return self._answer(
            clientDataJSON=client,
            authenticatorData=data,
            signature=signature,
            userHandle=base64url_to_bytes(self.handle),
        )


@pytest.fixture(autouse=True)
def multi_user(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "public_base_url", SITE)
    monkeypatch.setattr(settings, "rate_limiting_enabled", False)


@pytest.fixture(autouse=True)
def standing_clock(monkeypatch):
    """Authenticator codes change every 30 seconds. A test that runs across such a moment would fail by chance."""
    now = time.time()
    monkeypatch.setattr(second_factor, "time", SimpleNamespace(time=lambda: now))


@pytest.fixture
def app(db_session):
    """The real routes with sessions, also those that only exist when sign-in is switched on."""
    application = FastAPI()
    application.add_middleware(SessionMiddleware, secret_key="x" * 32)
    application.add_api_route("/auth", auth, methods=["POST"], response_model=None)
    application.include_router(steps_router)
    application.include_router(security_router, prefix="/api")
    application.include_router(admin_users_router, prefix="/api")
    application.include_router(account_pages)
    application.dependency_overrides[get_db] = lambda: db_session
    return application


@pytest.fixture
def people(db_session):
    """Two local accounts that already went through the first setup."""
    accounts = []
    for mail, name in ((MAIL, "chris"), (OTHER, "other")):
        accounts.append(LocalUser(email=mail, username=name, hashed_password=hash_password(PASSWORD), is_active=True))
        db_session.add(UserProfile(user_id=mail, onboarding_completed=True))
    db_session.add_all(accounts)
    db_session.commit()
    return accounts


@pytest.fixture
def browser(app):
    def _open() -> TestClient:
        return TestClient(app, base_url=SITE, follow_redirects=False)

    return _open


def _sign_in(client: TestClient, name: str = MAIL, password: str = PASSWORD):
    return client.post("/auth", data={"username": name, "password": password})


def _signed_in(client: TestClient) -> bool:
    return client.get("/api/account/security").status_code == 200


def _code(secret: str, offset: int = 0) -> str:
    return second_factor.totp_code(secret, int(second_factor.time.time()) // second_factor.PERIOD + offset)


def _switch_on(client: TestClient) -> tuple[str, list[str]]:
    """Set the second factor up and return its secret and recovery codes. Uses up the code of the previous step."""
    secret = client.post("/api/account/security/totp/start", json={"password": PASSWORD}).json()["secret"]
    answer = client.post("/api/account/security/totp/confirm", json={"code": _code(secret, -1)})
    assert answer.status_code == 200, answer.text
    return secret, answer.json()["recovery_codes"]


def _add_passkey(client: TestClient, device: Authenticator, name: str = "iPhone"):
    options = client.post("/api/account/security/passkeys/options", json={"password": PASSWORD}).json()
    return client.post("/api/account/security/passkeys", json={"credential": device.create(options), "name": name})


def _passkey_login(client: TestClient, device: Authenticator):
    options = client.post("/api/auth/passkey/options").json()
    return client.post("/login/passkey", data={"credential": json.dumps(device.get(options))})


# ── Authenticator app ────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(
    ("moment", "code"), [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")]
)
def test_codes_match_the_examples_of_the_standard(moment, code):
    """Last six digits of the SHA-1 examples in RFC 6238, appendix B."""
    assert second_factor.totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", moment // 30) == code


@pytest.mark.integration
def test_password_alone_signs_in_until_a_first_code_was_confirmed(browser, people):
    client = browser()
    assert _sign_in(client).headers["location"] == START
    client.post("/api/account/security/totp/start", json={"password": PASSWORD})
    assert client.get("/api/account/security").json()["totp_enabled"] is False
    assert client.post("/api/account/security/totp/confirm", json={"code": "abc"}).status_code == 422
    assert _sign_in(browser()).headers["location"] == START


@pytest.mark.integration
def test_sign_in_asks_for_the_code_and_signs_nobody_in_before(browser, people, db_session):
    client = browser()
    _sign_in(client)
    secret, codes = _switch_on(client)
    assert len(set(codes)) == 10
    stored = db_session.query(LocalUserTotp).one()
    assert secret not in stored.secret_encrypted
    assert not {row.code_hash for row in db_session.query(LocalUserRecoveryCode)} & {c.replace("-", "") for c in codes}

    sessions = db_session.query(UserSession).count()
    second = browser()
    assert _sign_in(second).headers["location"] == "/login/second-factor"
    assert not _signed_in(second)
    assert db_session.query(UserSession).count() == sessions
    page = second.get("/login/second-factor")
    assert page.status_code == 200
    assert 'autocomplete="one-time-code"' in page.text

    wrong = second.post("/login/second-factor", data={"code": "000000 "})
    assert wrong.status_code == 400
    assert not _signed_in(second)
    right = second.post("/login/second-factor", data={"code": _code(secret)})
    assert right.headers["location"] == START
    assert _signed_in(second)
    login = db_session.query(AuditLog).filter(AuditLog.action == "login").order_by(AuditLog.id.desc()).first()
    assert "local+totp" in str(login.details)


@pytest.mark.integration
def test_a_code_works_once(browser, people):
    client = browser()
    _sign_in(client)
    secret, _ = _switch_on(client)
    code = _code(secret)
    for expected in (302, 400):
        other = browser()
        _sign_in(other)
        assert other.post("/login/second-factor", data={"code": code}).status_code == expected


@pytest.mark.integration
def test_recovery_codes_work_once_each_however_they_are_typed(browser, people, db_session):
    client = browser()
    _sign_in(client)
    _, codes = _switch_on(client)
    for typed in (codes[0], codes[1].lower().replace("-", " ")):
        for expected in (302, 400):
            other = browser()
            _sign_in(other)
            assert other.post("/login/second-factor", data={"code": typed}).status_code == expected
    assert client.get("/api/account/security").json()["recovery_codes_left"] == 8

    renewed = client.post("/api/account/security/recovery-codes", json={"password": PASSWORD}).json()["recovery_codes"]
    other = browser()
    _sign_in(other)
    assert other.post("/login/second-factor", data={"code": codes[2]}).status_code == 400
    assert other.post("/login/second-factor", data={"code": renewed[0]}).status_code == 302


@pytest.mark.integration
def test_five_wrong_codes_end_the_sign_in_and_rest_the_app_but_not_the_recovery_codes(browser, people, db_session):
    client = browser()
    _sign_in(client)
    secret, codes = _switch_on(client)
    good = {_code(secret, offset) for offset in range(-2, 4)}
    wrong = next(f"{number:06d}" for number in range(100) if f"{number:06d}" not in good)
    attacker = browser()
    _sign_in(attacker)
    for _ in range(5):
        assert attacker.post("/login/second-factor", data={"code": wrong}).status_code == 400
    ended = attacker.post("/login/second-factor", data={"code": _code(secret)})
    assert ended.headers["location"] == "/login?error_key=auth.second_factor_expired"

    owner = browser()
    _sign_in(owner)
    assert owner.post("/login/second-factor", data={"code": _code(secret)}).status_code == 400  # rests
    assert owner.post("/login/second-factor", data={"code": codes[0]}).status_code == 302

    db_session.query(LocalUserTotp).update({"locked_until": datetime.now(timezone.utc) - timedelta(minutes=1)})
    db_session.commit()
    later = browser()
    _sign_in(later)
    assert later.post("/login/second-factor", data={"code": _code(secret)}).status_code == 302


@pytest.mark.integration
def test_an_old_cookie_does_not_bring_the_second_step_back(browser, people):
    client = browser()
    _sign_in(client)
    _, codes = _switch_on(client)
    waiting = browser()
    _sign_in(waiting)
    old_cookie = waiting.cookies.get("session")
    assert waiting.post("/login/second-factor", data={"code": codes[0]}).status_code == 302
    replay = browser()
    replay.cookies.set("session", old_cookie)
    answer = replay.post("/login/second-factor", data={"code": codes[1]})
    assert answer.headers["location"] == "/login?error_key=auth.second_factor_expired"
    assert not _signed_in(replay)


@pytest.mark.integration
@pytest.mark.parametrize("change", ["expired", "deactivated"])
def test_second_step_ends_when_too_late_or_deactivated(browser, people, db_session, change):
    client = browser()
    _sign_in(client)
    _, codes = _switch_on(client)
    waiting = browser()
    _sign_in(waiting)
    if change == "expired":
        db_session.query(LoginTicket).update({"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    else:
        db_session.query(LocalUser).filter(LocalUser.email == MAIL).update({"is_active": False})
    db_session.commit()
    for answer in (
        waiting.get("/login/second-factor"),
        waiting.post("/login/second-factor", data={"code": codes[0]}),
    ):
        assert answer.headers["location"] == "/login?error_key=auth.second_factor_expired"


@pytest.mark.integration
def test_switching_off_needs_the_password_and_removes_the_codes(browser, people, db_session):
    client = browser()
    _sign_in(client)
    _switch_on(client)
    assert client.post("/api/account/security/totp/disable", json={"password": "no"}).json() == {
        "detail": "wrong_password"
    }
    assert client.post("/api/account/security/totp/start", json={"password": PASSWORD}).status_code == 409
    assert client.post("/api/account/security/totp/disable", json={"password": PASSWORD}).status_code == 200
    assert db_session.query(LocalUserRecoveryCode).count() == 0
    assert _sign_in(browser()).headers["location"] == START


@pytest.mark.unit
def test_nothing_is_stored_without_encryption(db_session, people):
    with patch.object(second_factor, "encrypt_value", side_effect=lambda value: value):
        with pytest.raises(second_factor.SecondFactorError, match="no_encryption"):
            second_factor.start(db_session, people[0])
    assert db_session.query(LocalUserTotp).count() == 0


@pytest.mark.unit
def test_changing_the_session_secret_carries_the_authenticator_along(db_session, people, monkeypatch):
    from app.utils.encryption import reset_cipher_cache
    from app.utils.encryption_rotation import rotate_database_encryption

    old = settings.session_secret
    secret, _ = second_factor.start(db_session, people[0])
    monkeypatch.setattr(settings, "session_secret_previous", old)
    monkeypatch.setattr(settings, "session_secret", "another secret that is long enough for the check")
    reset_cipher_cache()
    try:
        assert rotate_database_encryption(db_session).rotated == 1
        monkeypatch.setattr(settings, "session_secret_previous", None)
        reset_cipher_cache()
        assert second_factor.confirm(db_session, people[0].id, _code(secret))
    finally:
        monkeypatch.undo()
        reset_cipher_cache()


# ── Passkeys ─────────────────────────────────────────────────────────────────


@pytest.mark.integration
def test_passkey_signs_in_without_password_and_second_step(browser, people, db_session):
    client, device = browser(), Authenticator()
    _sign_in(client)
    _switch_on(client)
    assert _add_passkey(client, device).status_code == 201
    listed = client.get("/api/account/security").json()["passkeys"]
    assert [one["name"] for one in listed] == ["iPhone"]
    assert listed[0]["last_used_at"] is None

    fresh = browser()
    assert _passkey_login(fresh, device).headers["location"] == START
    assert fresh.get("/api/account/security").json()["passkeys"][0]["last_used_at"]
    login = db_session.query(AuditLog).filter(AuditLog.action == "login").order_by(AuditLog.id.desc()).first()
    assert (login.user, "passkey" in str(login.details)) == (MAIL, True)


@pytest.mark.integration
def test_options_for_signing_in_name_no_account(browser, people):
    client = browser()
    _sign_in(client)
    _add_passkey(client, Authenticator())
    options = browser().post("/api/auth/passkey/options").json()
    assert not options.get("allowCredentials")
    assert options["userVerification"] == "required"
    assert options["rpId"] == "docs.example.com"
    assert MAIL not in json.dumps(options)


@pytest.mark.integration
def test_revoked_session_of_a_passkey_sign_in_ends(browser, people, db_session):
    client, device = browser(), Authenticator()
    _sign_in(client)
    _add_passkey(client, device)
    fresh = browser()
    _passkey_login(fresh, device)
    assert _signed_in(fresh)
    db_session.query(UserSession).update({"is_revoked": True})
    db_session.commit()
    assert not _signed_in(fresh)


@pytest.mark.integration
@pytest.mark.parametrize("fault", ["origin", "address", "person_not_checked", "key", "handle", "counter", "garbage"])
def test_refuses_a_passkey_answer_that_does_not_fit(browser, people, db_session, fault):
    client, device = browser(), Authenticator()
    _sign_in(client)
    _add_passkey(client, device)
    if fault == "origin":
        device.origin = "https://docs.example.com.evil.test"
    elif fault == "address":
        device.rp_id = "evil.test"
    elif fault == "person_not_checked":
        device.verified = False
    elif fault == "key":
        device.key = ec.generate_private_key(ec.SECP256R1())
    elif fault == "handle":
        device.handle = bytes_to_base64url(b"somebody else")
    elif fault == "counter":
        db_session.query(LocalUserPasskey).update({"sign_count": 99})
        db_session.commit()
    fresh = browser()
    if fault == "garbage":
        fresh.post("/api/auth/passkey/options")
        answer = fresh.post("/login/passkey", data={"credential": '{"rawId": 5}'})
    else:
        answer = _passkey_login(fresh, device)
    assert answer.headers["location"] == "/login?error_key=auth.passkey_failed"
    assert not _signed_in(fresh)


@pytest.mark.integration
def test_a_passkey_answer_works_once_and_only_in_its_browser(browser, people):
    client, device = browser(), Authenticator()
    _sign_in(client)
    _add_passkey(client, device)
    fresh = browser()
    options = fresh.post("/api/auth/passkey/options").json()
    cookie = fresh.cookies.get("session")
    answer = {"credential": json.dumps(device.get(options))}
    stranger = browser()
    stranger.post("/api/auth/passkey/options")
    assert "passkey_failed" in stranger.post("/login/passkey", data=answer).headers["location"]
    assert fresh.post("/login/passkey", data=answer).headers["location"] == START
    replay = browser()
    replay.cookies.set("session", cookie)
    assert "passkey_failed" in replay.post("/login/passkey", data=answer).headers["location"]


@pytest.mark.integration
@pytest.mark.parametrize("state", ["deactivated", "removed"])
def test_passkey_of_a_closed_account_or_a_removed_one_is_refused(browser, people, db_session, state):
    client, device = browser(), Authenticator()
    _sign_in(client)
    passkey_id = _add_passkey(client, device).json()["id"]
    if state == "deactivated":
        db_session.query(LocalUser).filter(LocalUser.email == MAIL).update({"is_active": False})
        db_session.commit()
    else:
        path = f"/api/account/security/passkeys/{passkey_id}/remove"
        assert client.post(path, json={"password": "no"}).status_code == 403
        assert client.post(path, json={"password": PASSWORD}).status_code == 200
    assert "passkey_failed" in _passkey_login(browser(), device).headers["location"]


@pytest.mark.integration
def test_adding_needs_password_and_a_started_step(browser, people):
    client, device = browser(), Authenticator()
    _sign_in(client)
    assert client.post("/api/account/security/passkeys/options", json={"password": "no"}).status_code == 403
    options = client.post("/api/account/security/passkeys/options", json={"password": PASSWORD}).json()
    body = {"credential": device.create(options), "name": ""}
    assert client.post("/api/account/security/passkeys", json=body).json()["name"] == "Passkey"
    assert client.post("/api/account/security/passkeys", json=body).json() == {"detail": "not_accepted"}


@pytest.mark.integration
def test_a_passkey_started_by_one_person_cannot_be_stored_for_another(browser, people, db_session):
    client, device = browser(), Authenticator()
    _sign_in(client)
    options = client.post("/api/account/security/passkeys/options", json={"password": PASSWORD}).json()
    _sign_in(client, OTHER)
    answer = client.post("/api/account/security/passkeys", json={"credential": device.create(options)})
    assert answer.status_code == 422
    assert db_session.query(LocalUserPasskey).count() == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("base", "host", "expected"),
    [
        ("https://docs.example.com:8443", "docs.example.com", ("docs.example.com", "https://docs.example.com:8443")),
        ("https://docs.example.com", "evil.test", ("docs.example.com", "https://docs.example.com")),
        ("http://nas.local:8000", "nas.local", None),
        ("https://192.168.1.5", "192.168.1.5", None),
        ("https://docs.example.com", "localhost:8000", ("localhost", "http://localhost:8000")),
    ],
)
def test_passkeys_are_bound_to_the_configured_address(monkeypatch, base, host, expected):
    from starlette.requests import Request

    monkeypatch.setattr(settings, "public_base_url", base)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "scheme": "http",
            "query_string": b"",
            "server": ("127.0.0.1", 8000),
            "headers": [(b"host", host.encode())],
        }
    )
    here = passkeys.site(request)
    assert (here and (here.rp_id, here.origin)) == expected


# ── Who may do what ──────────────────────────────────────────────────────────

_ROUTES = [
    ("GET", "/api/account/security"),
    ("POST", "/api/account/security/totp/start"),
    ("POST", "/api/account/security/totp/confirm"),
    ("POST", "/api/account/security/totp/disable"),
    ("POST", "/api/account/security/recovery-codes"),
    ("POST", "/api/account/security/passkeys/options"),
    ("POST", "/api/account/security/passkeys"),
    ("POST", "/api/account/security/passkeys/1/remove"),
]
_BODY = {"password": PASSWORD, "code": "1", "credential": {}}


@pytest.mark.integration
@pytest.mark.parametrize(("method", "path"), _ROUTES)
def test_routes_refuse_visitors_and_api_tokens(browser, people, db_session, method, path):
    from app.api.api_tokens import hash_token

    db_session.add(ApiToken(owner_id=MAIL, name="t", token_hash=hash_token("de_secret"), token_prefix="de_secret"))
    db_session.commit()
    for headers in ({}, {"Authorization": "Bearer de_secret"}):
        body = _BODY if method == "POST" else None
        assert browser().request(method, path, json=body, headers=headers).status_code == 401


@pytest.mark.integration
def test_nobody_sees_or_removes_the_passkey_of_somebody_else(browser, people, db_session):
    client = browser()
    _sign_in(client)
    passkey_id = _add_passkey(client, Authenticator()).json()["id"]
    _switch_on(client)
    stranger = browser()
    _sign_in(stranger, OTHER)
    state = stranger.get("/api/account/security").json()
    assert (state["passkeys"], state["totp_enabled"], state["recovery_codes_left"]) == ([], False, 0)
    path = f"/api/account/security/passkeys/{passkey_id}/remove"
    assert stranger.post(path, json={"password": PASSWORD}).status_code == 404
    assert db_session.query(LocalUserPasskey).count() == 1


@pytest.mark.integration
def test_people_of_another_provider_have_nothing_to_set_up_here(app, browser):
    from app.api import account_security

    app.dependency_overrides[account_security._signed_in] = lambda: {"sub": "single-sign-on", "email": MAIL}
    client = browser()
    assert client.get("/api/account/security").json() == {"local_account": False}
    answer = client.post("/api/account/security/totp/start", json={"password": PASSWORD})
    assert answer.json() == {"detail": "no_local_account"}


@pytest.mark.integration
def test_operator_resets_a_locked_out_account(app, browser, people, db_session):
    client, chris, other = browser(), browser(), browser()
    _sign_in(chris)
    _add_passkey(chris, Authenticator())
    _switch_on(chris)
    _sign_in(other, OTHER)
    _switch_on(other)
    path = f"/api/admin/users/local/{people[0].id}/reset-second-factor"
    assert client.post(path).status_code == 403
    app.dependency_overrides[_require_admin] = lambda: {"email": "admin@example.com", "is_admin": True}
    assert client.post(path).json() == {"reset": True, "email": MAIL}
    assert client.post("/api/admin/users/local/999/reset-second-factor").status_code == 404
    assert _sign_in(browser()).headers["location"] == START
    assert _sign_in(browser(), OTHER).headers["location"] == "/login/second-factor"
    assert db_session.query(LocalUserPasskey).count() == 0
    assert db_session.query(AuditLog).filter(AuditLog.action == "second_factor.admin_reset").one().resource_id == MAIL


@pytest.mark.integration
@pytest.mark.parametrize("way", ["operator", "person"])
def test_deleting_an_account_leaves_nothing_for_the_next_one_with_its_id(app, browser, people, db_session, way):
    from app.services.account_deletion import CONFIRMATION, delete_account

    chris = browser()
    _sign_in(chris)
    _add_passkey(chris, Authenticator())
    _switch_on(chris)
    login_tickets.issue(db_session, login_tickets.SECOND_FACTOR, people[0].id)
    if way == "operator":
        app.dependency_overrides[_require_admin] = lambda: {"email": "admin@example.com", "is_admin": True}
        assert browser().delete(f"/api/admin/users/local/{people[0].id}").status_code == 204
    else:
        with patch("app.services.account_deletion._delete_external_indexes"):
            delete_account(db_session, MAIL, confirmation=CONFIRMATION)
    for model in (LocalUserTotp, LocalUserRecoveryCode, LocalUserPasskey, LoginTicket):
        assert db_session.query(model).count() == 0, model


# ── Pages ────────────────────────────────────────────────────────────────────


@pytest.mark.integration
def test_sign_in_page_offers_a_passkey_and_shows_only_known_messages(monkeypatch):
    from app.auth import login

    application = FastAPI()
    application.add_middleware(SessionMiddleware, secret_key="x" * 32)
    application.add_api_route("/login", login, response_model=None)
    client = TestClient(application, base_url=SITE)
    page = client.get("/login?error_key=auth.passkey_failed").text
    assert "data-passkey-login" in page
    assert page.count("Signing in with the passkey did not work") == 2  # the message and the prepared one
    assert "security.password" not in client.get("/login?error_key=security.password").text
    monkeypatch.setattr(settings, "public_base_url", "http://nas.local")
    assert "data-passkey-login" not in client.get("/login").text


@pytest.mark.integration
def test_security_page_renders_and_needs_local_accounts(browser, monkeypatch):
    client = browser()
    page = client.get("/account/security").text
    assert "accountSecurity(" in page
    assert not re.findall(r">\s*(?:security|auth)\.[a-z_]+\s*<", page)
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    assert client.get("/account/security").headers["location"] == "/account/profile"
