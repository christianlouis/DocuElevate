"""Home mode: an installation at home shows no advertising, prices or legal pages of the hosted service."""

from unittest.mock import patch

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route
from starlette.testclient import TestClient

from app.auth import login
from app.config import settings
from app.models import LocalUser, UserProfile
from app.utils.features import legal_pages_enabled
from app.utils.subscription import check_upload_allowed, get_tier
from app.views.account_nav import billing_configured
from app.views.main_nav import build_main_nav

LINKED_PAGES = ("/about", "/license", "/help", "/cookies", "/data-processors")
PASSWORD_FILE = "/data/secrets/admin_password"


@pytest.fixture
def home(monkeypatch):
    """Switch home mode on."""
    monkeypatch.setattr(settings, "home_mode", True)
    monkeypatch.setattr(settings, "allow_local_signup", False)


@pytest.fixture
def sign_in_page():
    """The sign-in page alone: the test app runs without authentication and has no /login route."""
    app = Starlette(routes=[Route("/login", login)], middleware=[Middleware(SessionMiddleware, secret_key="x" * 32)])
    return TestClient(app)


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/pricing", "/imprint", "/support", "/terms", "/privacy"])
def test_hosted_pages_are_gone_at_home(client, monkeypatch, path):
    monkeypatch.setattr(settings, "home_mode", False)
    assert client.get(path).status_code == 200
    monkeypatch.setattr(settings, "home_mode", True)
    monkeypatch.setattr(settings, "allow_local_signup", False)
    assert client.get(path).status_code == 404


@pytest.mark.integration
def test_no_links_to_missing_pages(client, sign_in_page, home):
    for page in (*LINKED_PAGES, "/login"):
        response = (sign_in_page if page == "/login" else client).get(page)
        assert response.status_code == 200, page
        for path in ("/pricing", "/imprint", "/support", "/terms", "/privacy"):
            assert f'href="{path}' not in response.text, (page, path)


@pytest.mark.integration
def test_visitor_goes_straight_to_sign_in(client, home, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    with (
        patch("app.utils.setup_wizard.is_setup_required", return_value=False),
        patch("app.auth.get_current_user", return_value=None),
    ):
        response = client.get("/", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


@pytest.mark.unit
def test_open_registration_keeps_the_texts_people_must_accept(home, monkeypatch):
    assert legal_pages_enabled() is False
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "allow_local_signup", True)
    assert legal_pages_enabled() is True


@pytest.mark.unit
def test_public_menu_has_no_prices_and_no_billing(home, monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_x")
    assert "pricing" not in [item["key"] for item in build_main_nav("/", public=True)]
    assert billing_configured() is False


@pytest.mark.unit
def test_no_plan_limits_at_home(db_session, home, monkeypatch):
    from app.api.imap_accounts import _get_max_mailboxes
    from app.api.integrations import _get_max_destinations

    db_session.add(UserProfile(user_id="julia", subscription_tier="free"))
    db_session.commit()
    tier = get_tier("free", db_session)
    assert _get_max_destinations(tier) is None
    assert _get_max_mailboxes(tier) is None
    with (
        patch("app.utils.subscription.get_lifetime_file_count", return_value=10_000),
        patch("app.utils.subscription.get_month_file_count", return_value=10_000),
    ):
        check_upload_allowed(db_session, "julia", "free")

    monkeypatch.setattr(settings, "home_mode", False)
    assert get_tier("free", db_session)["lifetime_file_limit"] > 0


@pytest.mark.integration
def test_first_sign_in_hint_until_an_admin_exists(sign_in_page, db_session, home, monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "admin_password", "generated-secret-value")
    monkeypatch.setenv("DOCUELEVATE_ADMIN_PASSWORD_FILE", PASSWORD_FILE)
    with patch("app.database.SessionLocal", return_value=db_session):
        page = sign_in_page.get("/login").text
        assert PASSWORD_FILE in page
        assert "generated-secret-value" not in page

        db_session.add(
            LocalUser(email="c@example.com", username="c", hashed_password="x", is_admin=True, is_active=True)
        )
        db_session.commit()
        assert PASSWORD_FILE not in sign_in_page.get("/login").text


@pytest.mark.integration
def test_no_hint_outside_home_mode(sign_in_page, monkeypatch):
    monkeypatch.setattr(settings, "home_mode", False)
    monkeypatch.setenv("DOCUELEVATE_ADMIN_PASSWORD_FILE", PASSWORD_FILE)
    response = sign_in_page.get("/login")
    assert response.status_code == 200
    assert PASSWORD_FILE not in response.text
