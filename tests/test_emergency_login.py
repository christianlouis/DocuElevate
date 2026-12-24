"""One-time sign-in for the operator while single sign-on is unreachable (#1827)."""

import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import redis
from click.testing import CliRunner
from sqlalchemy.orm import sessionmaker
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.api.admin_overview import _attention
from app.auth import auth, get_admin_user
from app.cli import cli
from app.config import settings
from app.models import ApiToken, AuditLog, FileRecord, LocalUser, UserProfile, UserSession
from app.services import emergency_login
from app.utils.local_auth import hash_password
from app.utils.tribe_scope import ensure_personal_scope
from app.utils.user_scope import apply_owner_filter, get_current_owner_id

OWNER = "9f3c-single-sign-on-id"
MAIL = "chris@example.com"
MEMBER = "member@example.com"


class FakeRedis:
    """The four commands that are used, with a dict behind them."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.lifetime: dict[str, int] = {}

    def ping(self) -> bool:
        return True

    def set(self, key: str, value: str, ex: int) -> None:
        self.data[key], self.lifetime[key] = value, ex

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


@pytest.fixture(autouse=True)
def store(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "admin_password", "another-password")
    fake = FakeRedis()
    with patch.object(emergency_login, "_redis", return_value=fake):
        yield fake


@pytest.fixture
def notified():
    with patch("app.utils.notification.send_notification") as send:
        yield send


@pytest.fixture
def db(db_session):
    """An admin who only knows single sign-on, a member, and one document each."""
    db_session.add_all(
        [
            UserProfile(user_id=OWNER, display_name="Chris", contact_email=MAIL, is_complimentary=True),
            UserProfile(user_id=MEMBER, display_name="Member"),
            LocalUser(email=MEMBER, username="member", hashed_password=hash_password("pw"), is_active=True),
        ]
    )
    for owner in (OWNER, MEMBER):
        _tenant, tribe_id = ensure_personal_scope(db_session, owner)
        record = FileRecord(owner_id=owner, tribe_id=tribe_id, filehash=owner, original_filename=owner)
        record.local_filename, record.file_size = "/tmp/x", 1
        db_session.add(record)
    db_session.commit()
    return db_session


@pytest.fixture
def browser(db, notified):
    """The real sign-in handler plus one page that answers with the rights and documents of the visitor."""

    async def sign_in(request: Request):
        return await auth(request, db)

    async def me(request: Request):
        documents = apply_owner_filter(db.query(FileRecord), request)
        return JSONResponse(
            {
                "owner": get_current_owner_id(request),
                "admin": get_admin_user(request) is not None,
                "documents": [row.original_filename for row in documents],
            }
        )

    async def remember(request: Request):
        request.session["mobile_redirect_uri"] = "docuelevate://callback"
        return JSONResponse({})

    from starlette.applications import Starlette

    app = Starlette(
        routes=[Route("/auth", sign_in, methods=["POST"]), Route("/me", me), Route("/remember", remember)],
        middleware=[Middleware(SessionMiddleware, secret_key="x" * 40)],
    )
    return TestClient(app, follow_redirects=False)


def _issue(db, account: str = OWNER) -> str:
    return emergency_login.issue(db, emergency_login.find_admin(db, account))


def _sign_in(browser, password: str, username: str = OWNER) -> bool:
    location = browser.post("/auth", data={"username": username, "password": password}).headers["location"]
    return not location.startswith("/login")


@pytest.mark.unit
@pytest.mark.parametrize("multi_user", [True, False])
def test_admin_signs_in_once_and_sees_the_same_documents(browser, db, store, notified, monkeypatch, multi_user):
    monkeypatch.setattr(settings, "multi_user_enabled", multi_user)
    password = _issue(db)
    assert list(store.lifetime.values()) == [15 * 60]
    assert password not in json.dumps(store.data)

    assert _sign_in(browser, password, MAIL.upper())
    me = browser.get("/me").json()
    assert (me["owner"], me["admin"]) == (OWNER, True)
    assert me["documents"] == ([OWNER] if multi_user else [OWNER, MEMBER])

    # The password is used up, the session is short, and the use is on record.
    browser.cookies.clear()
    assert not _sign_in(browser, password)
    session = db.query(UserSession).one()
    assert session.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc) + timedelta(hours=8, minutes=1)
    rows = db.query(AuditLog).filter(AuditLog.action.like("emergency_login.%")).order_by(AuditLog.id).all()
    assert [(row.action, row.severity) for row in rows] == [
        ("emergency_login.issued", "critical"),
        ("emergency_login.used", "critical"),
    ]
    assert password not in "".join(str(row.details) for row in rows)
    assert _attention(db)["emergency_logins"] == 2
    assert "Chris" in notified.call_args.kwargs["message"]


@pytest.mark.unit
def test_without_the_command_there_is_no_way_in(browser, db, store):
    guess = emergency_login.PREFIX + "x" * 32
    assert not _sign_in(browser, guess)
    assert not _sign_in(browser, "")

    # Write access to Redis alone is not enough: the entry is not signed with SESSION_SECRET.
    entry = {"owner": OWNER, "expires": "99999999999", "signature": "0" * 64}
    store.data[emergency_login._KEY + emergency_login._digest("key", guess)] = json.dumps(entry)
    assert not _sign_in(browser, guess)

    # A real entry cannot be turned into one for another account.
    db.query(UserProfile).filter(UserProfile.user_id == MEMBER).update({"is_complimentary": True})
    db.query(LocalUser).delete()
    db.commit()
    password = _issue(db)
    key = next(k for k in store.data if json.loads(store.data[k])["signature"] != "0" * 64)
    store.data[key] = json.dumps({**json.loads(store.data[key]), "owner": MEMBER})
    assert not _sign_in(browser, password, MEMBER)
    assert db.query(UserSession).count() == 0


@pytest.mark.unit
def test_wrong_name_does_not_use_the_password_up(browser, db):
    password = _issue(db)
    assert not _sign_in(browser, password, MEMBER)
    assert _sign_in(browser, password)


@pytest.mark.unit
def test_expired_password_and_blocked_admin(browser, db):
    password = _issue(db)
    with patch("app.services.emergency_login.time.time", return_value=datetime.now().timestamp() + 16 * 60):
        assert not _sign_in(browser, password)
    db.query(UserProfile).filter(UserProfile.user_id == OWNER).update({"is_blocked": True})
    db.commit()
    assert not _sign_in(browser, password)


@pytest.mark.unit
def test_no_sign_in_without_a_record(browser, db):
    password = _issue(db)
    with patch("app.utils.audit_service.record_event", side_effect=RuntimeError("read-only")):
        assert not _sign_in(browser, password)
    assert db.query(UserSession).count() == 0


@pytest.mark.unit
def test_no_app_token_is_issued(browser, db):
    browser.get("/remember")
    assert _sign_in(browser, _issue(db))
    assert db.query(ApiToken).count() == 0


@pytest.mark.unit
def test_a_normal_password_with_the_same_beginning_still_works(browser, db):
    db.query(LocalUser).update({"hashed_password": hash_password("emergency-exit")})
    db.commit()
    assert _sign_in(browser, "emergency-exit", MEMBER)
    assert browser.get("/me").json()["admin"] is False


@pytest.mark.unit
def test_redis_failure_refuses(browser, db):
    password = _issue(db)
    with patch.object(emergency_login, "_redis", side_effect=redis.ConnectionError):
        assert not _sign_in(browser, password)
        with pytest.raises(emergency_login.EmergencyLoginError, match="no_redis"):
            _issue(db)


@pytest.fixture
def command(db):
    factory = sessionmaker(bind=db.get_bind())

    def run(*arguments: str, answer: str | None = None):
        with patch("app.database.SessionLocal", factory):
            return CliRunner().invoke(cli, ["emergency-login", *arguments], input=answer)

    return run


@pytest.mark.unit
def test_command_lists_admins_and_asks(command, browser, store):
    listed = command()
    assert listed.exit_code == 0
    assert OWNER in listed.output and MEMBER not in listed.output
    assert store.data == {}

    declined = command("--account", OWNER, answer="n\n")
    assert declined.exit_code != 0 and store.data == {}

    issued = command("--account", MAIL, answer="y\n")
    assert issued.exit_code == 0, issued.output
    password = re.search(r"emergency-\S{20,}", issued.output)
    assert password and _sign_in(browser, password[0])


@pytest.mark.unit
def test_command_refuses_others(command, store, monkeypatch):
    for account in (MEMBER, "nobody"):
        result = command("--account", account, "--yes")
        assert result.exit_code == 1 and "not an admin" in result.output
    monkeypatch.setattr(settings, "auth_enabled", False)
    result = command("--account", OWNER, "--yes")
    assert result.exit_code == 1 and "AUTH_ENABLED" in result.output
    assert store.data == {}
