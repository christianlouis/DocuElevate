"""Tests for the main navigation definition, the header it renders and the setup hub."""

import base64
import importlib
import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from itsdangerous import TimestampSigner

from app.views import main_nav
from app.views.main_nav import (
    ACCOUNT_NAV,
    MAIN_NAV,
    PUBLIC_NAV,
    SETUP_HOME_PATH,
    SETUP_NAV,
    NavItem,
    SetupGroup,
    build_account_nav,
    build_main_nav,
    build_setup_nav,
)

_ROOT = Path(__file__).resolve().parent.parent
_TRANSLATIONS = _ROOT / "frontend" / "translations"
_SESSION_SECRET = "test_secret_key_for_testing_must_be_at_least_32_characters_long"

# Pages that used to sit in the main menu or the account menu and are now reached through the setup hub.
# Personal settings live in the account area (/account/...); the hub links there.
_MOVED_TO_SETUP = (
    "/pipelines",
    "/integrations",
    "/account/privacy",
    "/account/tribes",
    "/account/api-tokens",
    "/account/devices",
    "/account/shared-links",
)


def _session_cookie(user: dict) -> str:
    """Return a signed session cookie for *user*."""
    data = base64.b64encode(json.dumps({"user": user}).encode()).decode("utf-8")
    return TimestampSigner(_SESSION_SECRET).sign(data).decode("utf-8")


def _header(html: str) -> str:
    """Return the main ``<nav>`` element of a rendered page."""
    match = re.search(r'<nav class="bg-white shadow relative".*?</nav>', html, re.DOTALL)
    assert match, "page has no main navigation"
    return match.group(0)


def _hrefs(html: str) -> list[str]:
    return re.findall(r'href="([^"]+)"', html)


# ── Definition ────────────────────────────────────────────────────────────────


@pytest.mark.unit
def test_main_menu_has_exactly_start_documents_setup():
    assert [(item.key, item.path) for item in MAIN_NAV] == [
        ("start", "/"),
        ("documents", "/files"),
        ("setup", SETUP_HOME_PATH),
    ]


@pytest.mark.unit
def test_account_menu_has_exactly_account_and_sign_out():
    assert [(item["key"], item["path"]) for item in build_account_nav()] == [
        ("account", "/account"),
        ("sign_out", "/logout"),
    ]


@pytest.mark.unit
def test_account_menu_shows_matters_while_the_new_interface_is_available(monkeypatch):
    monkeypatch.setattr("app.views.main_nav.interface_mode", lambda: "optional")
    assert [item["key"] for item in build_account_nav()] == ["matters", "letters", "account", "sign_out"]


@pytest.mark.unit
def test_setup_hub_does_not_take_the_path_of_the_setup_wizard():
    """``/setup`` stays the first-run wizard; the hub must not shadow it."""
    assert SETUP_HOME_PATH != "/setup"
    assert not SETUP_HOME_PATH.startswith("/setup?")


@pytest.mark.unit
def test_every_page_moved_out_of_the_menus_is_on_the_setup_hub():
    paths = {item["path"] for group in build_setup_nav() for item in group["items"]}
    assert set(_MOVED_TO_SETUP) <= paths


@pytest.mark.unit
def test_setup_keys_are_unique():
    items = [item for group in SETUP_NAV for item in group.items]
    assert len({item.key for item in items}) == len(items)
    assert len({group.key for group in SETUP_NAV}) == len(SETUP_NAV)


@pytest.mark.unit
@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_entry_has_its_translations(locale):
    translations = json.loads((_TRANSLATIONS / f"{locale}.json").read_text(encoding="utf-8"))
    for item in (*MAIN_NAV, *PUBLIC_NAV, *ACCOUNT_NAV):
        assert f"nav.{item.key}" in translations
    for group in SETUP_NAV:
        assert f"setup_hub.group.{group.key}" in translations
        for item in group.items:
            assert f"setup_hub.nav.{item.key}" in translations
            assert f"setup_hub.desc.{item.key}" in translations
    for key in ("setup_hub.page_title", "setup_hub.heading", "setup_hub.intro"):
        assert key in translations


@pytest.mark.unit
def test_every_nav_path_resolves_to_a_route(client):
    """An entry must never point at a page that does not exist."""
    items = [*MAIN_NAV, *PUBLIC_NAV, *ACCOUNT_NAV, *(item for group in SETUP_NAV for item in group.items)]
    for item in items:
        if item.path == "/logout":
            # Registered only while authentication is on (app/auth.py); the test app runs without it.
            continue
        response = client.get(item.path, follow_redirects=False)
        assert response.status_code != 404, f"{item.key} points at unknown path {item.path}"


@pytest.mark.unit
def test_current_entry_is_marked():
    def active(path: str) -> list[str]:
        return [item["key"] for item in build_main_nav(path) if item["active"]]

    assert active("/") == ["start"]
    assert active("/files") == ["documents"]
    assert active("/files/42") == ["documents"]
    assert active(SETUP_HOME_PATH) == ["setup"]
    # Pages the hub links to belong to "Setup".
    assert active("/pipelines") == ["setup"]
    assert active("/integrations") == ["setup"]
    # Account sections the hub also links to belong to the account area, not to "Setup".
    assert active("/account/devices") == []
    assert active("/account/privacy") == []
    # "Start" is only the home page, and a shared prefix is not a match.
    assert active("/upload") == []
    assert active("/files-other") == []


@pytest.mark.unit
def test_public_menu_is_separate_from_the_app_menu():
    assert [item["key"] for item in build_main_nav("/pricing", public=True)] == ["pricing", "about"]
    assert [item["active"] for item in build_main_nav("/pricing", public=True)] == [True, False]


@pytest.mark.unit
def test_switched_off_entries_and_empty_groups_are_hidden():
    groups = (
        SetupGroup("sources", (NavItem("on", "/on", "i"), NavItem("off", "/off", "i", enabled=lambda: False))),
        SetupGroup("processing", (NavItem("off2", "/off2", "i", enabled=lambda: False),)),
    )
    with patch.object(main_nav, "SETUP_NAV", groups):
        nav = build_setup_nav()
        assert [item["key"] for item in build_main_nav("/off") if item["active"]] == []
        assert [item["key"] for item in build_main_nav("/on") if item["active"]] == ["setup"]
    assert nav == [{"key": "sources", "items": [{"key": "on", "path": "/on", "icon": "i"}]}]


# ── Rendered header ───────────────────────────────────────────────────────────


@pytest.mark.unit
def test_header_shows_the_three_entries_and_the_upload_button(client):
    response = client.get("/upload")
    assert response.status_code == 200
    header = _header(response.text)
    hrefs = _hrefs(header)

    # Desktop and mobile menu are rendered from the same list.
    for path in ("/files", SETUP_HOME_PATH):
        assert hrefs.count(path) == 2, path
    assert 'id="navUploadButton"' in header
    assert hrefs.count("/upload") == 1
    for path in ("/search", *_MOVED_TO_SETUP):
        assert path not in hrefs, f"{path} is back in the header"
    # Help, notifications, language and dark mode stay.
    assert "/help" in hrefs
    assert 'id="notificationBell"' in header
    assert 'id="darkModeToggle"' in header
    assert "setLanguage" in header


@pytest.mark.unit
def test_header_marks_the_current_page(client):
    header = _header(client.get("/pipelines").text)
    current = re.findall(r'<a href="([^"]+)"[^>]*aria-current="page"', header)
    assert current == [SETUP_HOME_PATH, SETUP_HOME_PATH]


@pytest.mark.unit
def test_account_menu_is_rendered_by_the_template(client):
    client.cookies.set("session", _session_cookie({"id": "u1", "email": "user@example.com", "name": "Uma <User>"}))
    header = _header(client.get("/upload").text)

    assert 'id="accountMenuButton"' in header
    assert 'role="menu"' in header
    assert "Uma &lt;User&gt;" in header
    assert "Uma <User>" not in header
    assert "user@example.com" in header
    hrefs = _hrefs(header)
    assert hrefs.count("/account") == 2
    assert hrefs.count("/logout") == 2
    assert "/login" not in hrefs
    # A regular user gets no admin link.
    assert "/admin" not in hrefs


@pytest.mark.unit
def test_admin_gets_one_admin_link_per_menu(client):
    client.cookies.set("session", _session_cookie({"id": "admin", "email": "admin@example.com", "is_admin": True}))
    hrefs = _hrefs(_header(client.get("/upload").text))
    assert hrefs.count("/admin") == 2
    assert not [href for href in hrefs if href.startswith("/admin/")]


@pytest.mark.unit
def test_visitor_gets_sign_in_links_instead_of_the_account_menu(client):
    with patch("app.views.base.settings.auth_enabled", True), patch("app.views.base.settings.multi_user_enabled", True):
        response = client.get("/help")
    header = _header(response.text)
    hrefs = _hrefs(header)
    assert 'id="accountMenuButton"' not in header
    assert hrefs.count("/login") == 2
    assert hrefs.count("/pricing") >= 2
    assert "/files" not in hrefs
    assert 'id="navUploadButton"' not in header


@pytest.mark.unit
def test_error_page_keeps_the_menus(client):
    """Error pages render from their own template environment and must still show the header."""
    client.cookies.set("session", _session_cookie({"id": "admin", "email": "admin@example.com", "is_admin": True}))
    with patch("app.views.license_routes.Path") as mock_path:
        mock_path.return_value.exists.return_value = False
        response = client.get("/licenses/lgpl.txt")
    assert response.status_code == 404
    header = _header(response.text)
    hrefs = _hrefs(header)
    assert hrefs.count(SETUP_HOME_PATH) == 2
    assert hrefs.count("/admin") == 2
    assert 'id="accountMenuButton"' in header


@pytest.mark.unit
def test_common_js_no_longer_builds_the_menu():
    script = (_ROOT / "frontend/static/js/common.js").read_text(encoding="utf-8")
    for path in ("'/profile'", "'/logout'", "'/tribes'", "'/login'"):
        assert path not in script
    assert "innerHTML" not in script


# ── Setup hub ─────────────────────────────────────────────────────────────────


@pytest.mark.unit
def test_setup_hub_links_to_every_setup_page(client):
    response = client.get(SETUP_HOME_PATH)
    assert response.status_code == 200
    main = response.text.split('<main id="main-content"', 1)[1].split("</main>", 1)[0]
    # Sources and destinations jump to their section of the integrations page (#1412).
    hrefs = [href.split("#", 1)[0] for href in _hrefs(main)]
    for group in build_setup_nav():
        assert f'id="setup-group-{group["key"]}"' in main
        for item in group["items"]:
            assert item["path"] in hrefs


@pytest.mark.unit
def test_setup_wizard_still_answers_on_its_own_path(client):
    response = client.get("/setup?step=1")
    assert response.status_code == 200
    assert 'action="/setup"' in response.text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_setup_hub_requires_login():
    """With authentication on, the hub sends a visitor without a session to the login page."""
    from app.views import setup_hub

    with patch("app.auth.AUTH_ENABLED", True):
        guarded = importlib.reload(setup_hub)
    try:
        request = MagicMock()
        request.session = {}
        request.url = "http://localhost" + SETUP_HOME_PATH
        response = await guarded.setup_hub(request=request)
        assert response.status_code == 302
        assert response.headers["location"] == "/login"
    finally:
        importlib.reload(setup_hub)
