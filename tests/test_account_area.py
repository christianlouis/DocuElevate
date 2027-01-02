"""Tests for the account area: navigation registry, the /account frame and the moved pages."""

import importlib
import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import settings
from app.views.account_nav import (
    ACCOUNT_AREA_NAV,
    ACCOUNT_HOME_PATH,
    MOVED_ACCOUNT_PAGES,
    billing_configured,
    build_account_area_nav,
)

_ROOT = Path(__file__).resolve().parent.parent
_TRANSLATIONS = _ROOT / "frontend" / "translations"
_USER = {"id": "u1", "sub": "u1", "email": "user@example.com", "name": "User One"}

# Every section that renders inside the account frame for a signed-in user. The sign-ins need a provider and an account:
# see test_account_logins.py.
_SECTIONS = [
    item.path
    for group in ACCOUNT_AREA_NAV
    for item in group.items
    if item.path not in ("/account/delete", "/account/logins")
]

# (module, handler) of every login-protected account page.
_GUARDED_VIEWS = [
    ("app.views.account", "account_home", ACCOUNT_HOME_PATH),
    ("app.views.account", "post_in", "/account/post-in"),
    ("app.views.account", "post_out", "/account/post-out"),
    ("app.views.profile", "profile_page", "/account/profile"),
    ("app.views.privacy_rules", "privacy_rules_page", "/account/privacy"),
    ("app.views.account_logins", "logins_page", "/account/logins"),
    ("app.views.account", "security_page", "/account/security"),
    ("app.views.account", "pdf_passwords_page", "/account/pdf-passwords"),
    ("app.views.account", "separator_sheets_page", "/account/separator-sheets"),
    ("app.views.tribes", "tribes_page", "/account/tribes"),
    ("app.views.tribes", "readers_page", "/account/readers"),
    ("app.views.devices", "devices_page", "/account/devices"),
    ("app.views.api_tokens", "api_tokens_page", "/account/api-tokens"),
    ("app.views.shared_links", "shared_links_page", "/account/shared-links"),
    ("app.views.emergency_folder", "emergency_folder_page", "/account/emergency-folder"),
    ("app.views.subscriptions", "my_subscription_page", "/account/plan"),
]


def _sidebar(html: str) -> str:
    match = re.search(r'<nav[^>]*id="accountSidebarNav".*?</nav>', html, re.DOTALL)
    assert match, "page has no account sidebar"
    return match.group(0)


# ── Registry ─────────────────────────────────────────────────────────────────


@pytest.mark.unit
def test_account_nav_lists_the_sections_in_order():
    with patch.object(settings, "multi_user_enabled", True), patch.object(settings, "stripe_secret_key", "sk_test"):
        keys = [item["key"] for group in build_account_area_nav() for item in group["items"]]
    assert keys == [
        "profile",
        "privacy",
        "pdf_passwords",
        "separator_sheets",
        "letters",
        "addresses",
        "places",
        "accuracy",
        "topic_folders",
        "context",
        "financial_accounts",
        "tribes",
        "readers",
        "calendar",
        "notifications",
        "devices",
        "scan_apps",
        "api_tokens",
        "shared_links",
        "emergency_folder",
        "plan",
        "delete",
    ]


@pytest.mark.unit
def test_account_nav_keys_and_paths_are_unique_and_below_account():
    items = [item for group in ACCOUNT_AREA_NAV for item in group.items]
    assert len({item.key for item in items}) == len(items)
    assert len({item.path for item in items}) == len(items)
    assert all(item.path.startswith(ACCOUNT_HOME_PATH + "/") for item in items)


@pytest.mark.unit
@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_account_nav_entry_has_its_translations(locale):
    translations = json.loads((_TRANSLATIONS / f"{locale}.json").read_text(encoding="utf-8"))
    for key in ("account.nav_label", "account.menu_button", "account.group.danger"):
        assert key in translations
    for group in ACCOUNT_AREA_NAV:
        for item in group.items:
            assert f"account.nav.{item.key}" in translations


@pytest.mark.unit
def test_plan_entry_needs_billing():
    def keys() -> set[str]:
        return {item["key"] for group in build_account_area_nav() for item in group["items"]}

    with patch.object(settings, "multi_user_enabled", True), patch.object(settings, "stripe_secret_key", None):
        assert not billing_configured()
        assert "plan" not in keys()
    with patch.object(settings, "multi_user_enabled", False), patch.object(settings, "stripe_secret_key", "sk_test"):
        assert "plan" not in keys()
    with patch.object(settings, "multi_user_enabled", True), patch.object(settings, "stripe_secret_key", "sk_test"):
        assert billing_configured()
        assert "plan" in keys()


@pytest.mark.unit
def test_active_entry_matches_section_only():
    def active(path: str) -> set[str]:
        return {item["key"] for group in build_account_area_nav(path) for item in group["items"] if item["active"]}

    assert active("/account/profile") == {"profile"}
    assert active("/account/privacy") == {"privacy"}
    assert active("/account/pdf-passwords") == {"pdf_passwords"}
    assert active("/account/delete") == {"delete"}
    assert active("/account/profile-other") == set()


@pytest.mark.unit
def test_every_moved_page_points_into_the_account_area():
    paths = {item.path for group in ACCOUNT_AREA_NAV for item in group.items}
    assert set(MOVED_ACCOUNT_PAGES.values()) <= paths


# ── Frame and sections ───────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize("path", _SECTIONS)
def test_section_renders_inside_the_account_frame(client, path):
    with (
        patch.object(settings, "multi_user_enabled", True),
        patch.object(settings, "stripe_secret_key", "sk_test"),
        patch.object(settings, "sftp_intake_enabled", True),
        patch.object(settings, "inbound_mail_address_pattern", "{name}@inbox.example.com"),
        patch.object(settings, "inbound_mail_secret", "0123456789abcdef"),
        patch.object(settings, "mcp_remote_enabled", True),
        patch.object(
            settings,
            "auth_enabled",
            path in ("/account/assistants", "/account/security", "/account/rules", "/account/activity"),
        ),
        patch.object(settings, "public_base_url", "https://docs.example.com"),
        patch.object(settings, "tribe_billing_enabled", path == "/account/recommend"),
        patch.object(settings, "referral_program_enabled", True),
        patch("app.views.referrals.get_current_owner_id", return_value="anna"),
        patch("app.views.tribes.get_current_owner_id", return_value="anna"),
        patch("app.views.assignment_rules.get_current_owner_id", return_value="anna"),
    ):
        response = client.get(path, follow_redirects=False)
    assert response.status_code == 200
    sidebar = _sidebar(response.text)
    current = re.findall(r'<a href="([^"]+)"[^>]*aria-current="page"', sidebar)
    assert current == [path]
    assert 'href="/account/delete"' in sidebar


@pytest.mark.unit
def test_plan_entry_is_hidden_in_the_sidebar_without_billing(client):
    with patch.object(settings, "stripe_secret_key", None):
        sidebar = _sidebar(client.get("/account/profile").text)
    assert 'href="/account/plan"' not in sidebar
    assert 'href="/account/privacy"' in sidebar


@pytest.mark.unit
def test_account_home_opens_the_profile(client):
    response = client.get(ACCOUNT_HOME_PATH, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/account/profile"


@pytest.mark.unit
def test_privacy_page_carries_the_ai_card_and_privacy_rules(client):
    html = client.get("/account/privacy").text
    assert 'id="ai-heading"' in html
    assert 'id="ai-key"' in html
    assert 'id="ocr-key"' in html
    assert 'x-data="aiKeySettings()"' in html
    assert 'x-data="aiProcessingSwitch()"' in html
    assert 'id="ai-toggle"' in html
    assert "/api/profile/ai-key" in html
    assert 'href="/data-processors"' in html
    assert 'x-data="privacyRules()"' in html
    assert "/api/privacy-rules/" in html


@pytest.mark.unit
def test_ai_switch_saves_only_its_own_field(client):
    html = client.get("/account/privacy").text
    assert "JSON.stringify({ [field]: wanted })" in html
    assert "save('ai_training_allowed')" in html


@pytest.mark.unit
def test_profile_no_longer_carries_the_ai_card_but_points_to_it(client):
    html = client.get("/account/profile").text
    assert 'id="ai-heading"' not in html
    assert 'id="ai-key"' not in html
    assert "ai_processing_enabled" not in html
    assert 'href="/account/privacy#ai-heading"' in html
    # Old deep links (/profile#ai-key) are forwarded by the browser after the redirect.
    assert "location.replace('/account/privacy' + location.hash)" in html


@pytest.mark.unit
def test_data_processors_page_links_to_the_new_ai_switch(client):
    with patch("app.views.general.get_current_owner_id", return_value="u1"):
        html = client.get("/data-processors").text
    assert 'href="/account/privacy#ai-heading"' in html


# ── Account deletion ─────────────────────────────────────────────────────────


@pytest.mark.unit
def test_delete_section_renders_in_the_frame_for_signed_in_users(client):
    with patch("app.auth.get_current_user", return_value=_USER):
        response = client.get("/account/delete")
    assert response.status_code == 200
    sidebar = _sidebar(response.text)
    assert re.findall(r'<a href="([^"]+)"[^>]*aria-current="page"', sidebar) == ["/account/delete"]
    # The confirmation step is unchanged.
    assert "DELETE MY ACCOUNT" in response.text
    assert "confirmation !== 'DELETE MY ACCOUNT'" in response.text
    assert "/api/account" in response.text
    assert "X-CSRF-Token" in response.text


@pytest.mark.unit
def test_delete_page_stays_public_for_visitors(client):
    with patch("app.auth.get_current_user", return_value=None):
        response = client.get("/account/delete")
    assert response.status_code == 200
    assert 'id="accountSidebarNav"' not in response.text
    assert "DELETE MY ACCOUNT" in response.text
    assert 'href="/login"' in response.text


# ── Redirects ────────────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(("old_path", "new_path"), sorted(MOVED_ACCOUNT_PAGES.items()))
def test_old_path_redirects_permanently(client, old_path, new_path):
    response = client.get(old_path, follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == new_path


@pytest.mark.unit
@pytest.mark.parametrize(("old_path", "new_path"), sorted(MOVED_ACCOUNT_PAGES.items()))
def test_old_path_redirect_keeps_query_string(client, old_path, new_path):
    response = client.get(f"{old_path}?file_id=7&q=a%20b", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == f"{new_path}?file_id=7&q=a%20b"


@pytest.mark.unit
def test_every_former_account_menu_target_is_reachable_from_the_account_area():
    """Done-when of #1409: every former user-menu target has a section in the sidebar."""
    with patch.object(settings, "multi_user_enabled", True), patch.object(settings, "stripe_secret_key", "sk_test"):
        paths = {item["path"] for group in build_account_area_nav() for item in group["items"]}
    for old_path in ("/profile", "/privacy-rules", "/tribes", "/devices", "/api-tokens", "/shared-links"):
        assert MOVED_ACCOUNT_PAGES[old_path] in paths
    assert MOVED_ACCOUNT_PAGES["/subscription"] in paths
    assert "/account/delete" in paths


# ── Login protection ─────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("module_name", "handler", "path"), _GUARDED_VIEWS)
async def test_account_pages_send_visitors_to_the_login_page(module_name, handler, path):
    """With authentication on, a visitor without a session is sent to the login page."""
    module = importlib.import_module(module_name)
    with patch("app.auth.AUTH_ENABLED", True):
        guarded = importlib.reload(module)
    try:
        request = MagicMock()
        request.session = {}
        request.url = "http://localhost" + path
        kwargs = {"request": request}
        if handler in ("profile_page", "my_subscription_page"):
            kwargs["db"] = MagicMock()
        response = await getattr(guarded, handler)(**kwargs)
        assert response.status_code == 302
        assert response.headers["location"] == "/login"
    finally:
        importlib.reload(module)


@pytest.mark.unit
def test_old_teams_page_redirects_to_tribes(client):
    """The former /account/teams address (also used in old invitation links) moves to /account/tribes."""
    response = client.get("/account/teams", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == "/account/tribes"
