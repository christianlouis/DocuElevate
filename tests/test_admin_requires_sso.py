"""Admin rights only after a sign-in through the provider (ADMIN_REQUIRES_SSO)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import app.auth as auth_module
from app.config import settings
from app.models import LocalUser, UserSession
from app.utils.local_auth import hash_password

ADMIN = {"sub": "chris", "email": "chris@example.com", "is_admin": True}


@pytest.fixture(autouse=True)
def sso(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "admin_requires_sso", True)
    monkeypatch.setattr(settings, "admin_username", "operator")
    monkeypatch.setattr(settings, "admin_password", "a-long-password")
    monkeypatch.setattr(auth_module, "OAUTH_CONFIGURED", True)


@pytest.fixture
def browser(db_session):
    """A small app with the real sign-in functions and one page per kind of check."""

    async def sign_in_as(request: Request) -> JSONResponse:
        request.session["user"] = {**ADMIN, **dict(request.query_params)}
        request.session["_session_token"] = "token"
        return JSONResponse({})

    async def state(request: Request) -> JSONResponse:
        admin = auth_module.get_admin_user(request) is not None
        return JSONResponse({"admin": admin, "raw": request.session.get("user", {}).get("is_admin")})

    async def page(request: Request) -> JSONResponse:
        return JSONResponse({"admin": auth_module.get_admin_user(request) is not None})

    async def local(request: Request):
        return await auth_module.auth(request, db_session)

    async def callback(request: Request):
        return await auth_module.oauth_callback(request, db_session)

    with (
        patch.object(auth_module, "AUTH_ENABLED", True),
        patch("app.utils.session_manager.validate_session", return_value=MagicMock()),
        patch.object(auth_module, "_deletion_fenced", return_value=False),
    ):
        guarded = auth_module.require_login(page)
        routes = [
            Route("/sign-in-as", sign_in_as),
            Route("/state", state),
            Route("/auth", local, methods=["POST"]),
            Route("/callback", callback),
            *(Route(path, guarded) for path in ("/admin", "/admin/users", "/files", "/api/admin/users")),
        ]
        from starlette.applications import Starlette

        app = Starlette(routes=routes, middleware=[Middleware(SessionMiddleware, secret_key="x" * 40)])
        with TestClient(app, follow_redirects=False) as client:
            yield client


@pytest.mark.unit
@pytest.mark.parametrize(
    ("method", "admin"), [("oidc", True), ("emergency", True), ("local", False), ("social", False), (None, False)]
)
def test_only_the_provider_and_the_emergency_password_carry_admin_rights(browser, method, admin):
    browser.get("/sign-in-as", params={"auth_method": method} if method else {})
    # "raw" is for code that reads the session itself.
    assert browser.get("/state").json() == {"admin": admin, "raw": admin}


@pytest.mark.unit
def test_switched_off_nothing_changes(browser, monkeypatch):
    monkeypatch.setattr(settings, "admin_requires_sso", False)
    browser.get("/sign-in-as", params={"auth_method": "local"})
    assert browser.get("/state").json()["admin"] is True
    assert browser.get("/admin").json() == {"admin": True}


@pytest.mark.unit
def test_admin_pages_lead_to_the_provider_first(browser):
    browser.get("/sign-in-as", params={"auth_method": "local"})
    for path in ("/admin", "/admin/users"):
        answer = browser.get(path)
        assert (answer.status_code, answer.headers["location"]) == (302, "/oauth-login")
    # Other pages open, and the API answers without admin rights instead of redirecting.
    assert browser.get("/files").json() == {"admin": False}
    assert browser.get("/api/admin/users").json() == {"admin": False}


@pytest.mark.unit
def test_no_loop_for_somebody_who_is_no_admin_at_the_provider(browser):
    browser.get("/sign-in-as", params={"auth_method": "oidc", "is_admin": ""})
    assert browser.get("/admin").json() == {"admin": False}


@pytest.mark.unit
def test_the_operator_password_signs_nobody_in(browser, db_session, monkeypatch):
    form = {"username": "operator", "password": "a-long-password"}
    assert "Invalid" in browser.post("/auth", data=form).headers["location"]
    assert db_session.query(UserSession).count() == 0
    monkeypatch.setattr(settings, "admin_requires_sso", False)
    assert "error" not in browser.post("/auth", data=form).headers["location"]


@pytest.mark.unit
def test_a_local_admin_signs_in_without_admin_rights(browser, db_session):
    db_session.add(
        LocalUser(
            email="a@example.com", username="a", hashed_password=hash_password("pw"), is_active=True, is_admin=True
        )
    )
    db_session.commit()
    assert "error" not in browser.post("/auth", data={"username": "a", "password": "pw"}).headers["location"]
    assert browser.get("/state").json() == {"admin": False, "raw": False}


@pytest.mark.unit
@pytest.mark.parametrize(("groups", "admin"), [(["admin"], True), (["family"], False)])
def test_the_provider_decides_by_group(browser, groups, admin):
    provider = MagicMock()
    userinfo = {"sub": "chris", "email": "chris@example.com", "groups": groups}
    provider.authentik.authorize_access_token = AsyncMock(return_value={"userinfo": userinfo})
    with patch.object(auth_module, "oauth", provider):
        assert "error" not in browser.get("/callback").headers["location"]
    assert browser.get("/state").json()["admin"] is admin
