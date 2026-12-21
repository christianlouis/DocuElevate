"""Tests for the admin area: navigation registry and the /admin landing page."""

import base64
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

from app.config import settings
from app.utils.i18n import translate
from app.views.admin_nav import ADMIN_NAV, build_admin_nav

_TRANSLATIONS = Path(__file__).resolve().parent.parent / "frontend" / "translations"
_SESSION_SECRET = "test_secret_key_for_testing_must_be_at_least_32_characters_long"


def _session_cookie(user: dict) -> str:
    """Return a signed session cookie for *user*."""
    data = base64.b64encode(json.dumps({"user": user}).encode()).decode("utf-8")
    return TimestampSigner(_SESSION_SECRET).sign(data).decode("utf-8")


@pytest.mark.unit
@patch.object(settings, "vector_index_enabled", True)
def test_every_admin_nav_path_resolves_to_a_route(client):
    """A registry entry must never point at a page that does not exist."""
    for group in ADMIN_NAV:
        for item in group.items:
            if item.external:
                continue
            response = client.get(item.path, follow_redirects=False)
            assert response.status_code != 404, f"{item.key} points at unknown path {item.path}"


@pytest.mark.unit
@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_admin_nav_entry_has_label_and_description(locale: str) -> None:
    """New entries use the English label and description until the locale sync runs."""
    translations = json.loads((_TRANSLATIONS / f"{locale}.json").read_text(encoding="utf-8"))
    english = json.loads((_TRANSLATIONS / "en.json").read_text(encoding="utf-8"))
    for group in ADMIN_NAV:
        assert f"admin.group.{group.key}" in translations
        for item in group.items:
            for key in (f"admin.nav.{item.key}", f"admin.desc.{item.key}"):
                assert english[key]
                assert translate(key, locale) == translations.get(key, english[key])


@pytest.mark.unit
def test_admin_nav_keys_and_paths_are_unique():
    items = [item for group in ADMIN_NAV for item in group.items]
    assert len({item.key for item in items}) == len(items)
    assert len({item.path for item in items}) == len(items)


@pytest.mark.unit
def test_switched_off_entries_and_empty_groups_are_hidden():
    with (
        patch.object(settings, "enable_factory_reset", False),
        patch.object(settings, "multi_user_enabled", False),
    ):
        nav = build_admin_nav("/admin")
    keys = {item["key"] for group in nav for item in group["items"]}
    assert "system_reset" not in keys
    assert "plans" not in keys
    assert "danger" not in {group["key"] for group in nav}

    with patch.object(settings, "enable_factory_reset", True):
        nav = build_admin_nav("/admin")
    assert "danger" in {group["key"] for group in nav}


@pytest.mark.unit
@pytest.mark.parametrize("enabled", [False, True])
def test_similarity_navigation_follows_vector_index(client: TestClient, enabled: bool) -> None:
    """The dashboard link and the bookmarked page follow the same setting."""
    with (
        patch.object(settings, "vector_index_enabled", enabled),
        patch("app.views.admin.get_admin_user", return_value={"is_admin": True}),
        patch("app.auth.get_admin_user", return_value={"is_admin": True}),
    ):
        home = client.get("/admin")
        assert home.status_code == 200
        assert ('href="/admin/similarity"' in home.text) is enabled
        assert client.get("/admin/similarity").status_code == (200 if enabled else 404)


@pytest.mark.unit
def test_old_similarity_address_redirects_permanently(client: TestClient) -> None:
    """Bookmarks of ``/similarity`` keep working through a 308 that keeps the query string."""
    response = client.get("/similarity?page=2", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == "/admin/similarity?page=2"


@pytest.mark.unit
def test_similarity_dashboard_uses_the_admin_layout_and_requires_an_admin(client: TestClient) -> None:
    with patch.object(settings, "vector_index_enabled", True):
        with patch("app.auth.get_admin_user", return_value={"is_admin": True}):
            page = client.get("/admin/similarity")
        assert page.status_code == 200
        assert 'id="adminSidebarNav"' in page.text or "adminSidebarNav" in page.text
        with patch("app.auth.get_admin_user", return_value=None):
            denied = client.get("/admin/similarity", follow_redirects=False)
        assert denied.status_code == 302
        assert denied.headers["location"] == "/"


@pytest.mark.unit
def test_active_entry_matches_page_and_subpages_only():
    def active(path: str) -> set[str]:
        return {item["key"] for group in build_admin_nav(path) for item in group["items"] if item["active"]}

    assert active("/admin/users") == {"users"}
    assert active("/admin/users/42") == {"users"}
    assert active("/admin") == set()
    # "/settings" must not light up for an unrelated path with the same prefix.
    assert active("/settings-other") == set()


@pytest.mark.unit
def test_admin_home_redirects_non_admins(client):
    with patch("app.views.admin.get_admin_user", return_value=None):
        response = client.get("/admin", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/"


@pytest.mark.unit
def test_admin_home_lists_every_visible_page(client):
    with patch("app.views.admin.get_admin_user", return_value={"is_admin": True, "email": "admin@example.com"}):
        response = client.get("/admin")
    assert response.status_code == 200
    for group in build_admin_nav("/admin"):
        for item in group["items"]:
            assert f'href="{item["path"]}"' in response.text


@pytest.mark.unit
def test_main_menu_links_to_admin_area_instead_of_listing_pages(client):
    """The main menu carries one admin link for administrators; the page list lives in the admin area."""
    client.cookies.set("session", _session_cookie({"id": "admin", "email": "admin@example.com", "is_admin": True}))
    response = client.get("/upload")
    assert response.status_code == 200
    assert 'href="/admin"' in response.text
    assert 'href="/admin/scheduled-jobs"' not in response.text


# ---------------------------------------------------------------------------
# Pages that moved under /admin (settings, status)
# ---------------------------------------------------------------------------

_MOVED_PAGES = [("/settings", "/admin/settings"), ("/status", "/admin/status")]
_ADMIN_USER = {"id": "admin", "email": "admin@example.com", "is_admin": True}


@pytest.mark.unit
@pytest.mark.parametrize(("old_path", "new_path"), _MOVED_PAGES)
def test_old_path_redirects_permanently(client, old_path: str, new_path: str):
    response = client.get(old_path, follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == new_path


@pytest.mark.unit
@pytest.mark.parametrize(("old_path", "new_path"), _MOVED_PAGES)
def test_old_path_redirect_keeps_query_string(client, old_path: str, new_path: str):
    response = client.get(f"{old_path}?tab=near&q=a%20b", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == f"{new_path}?tab=near&q=a%20b"


@pytest.mark.unit
@pytest.mark.parametrize("new_path", [new for _, new in _MOVED_PAGES])
def test_moved_page_renders_in_admin_frame_for_admins(client, new_path: str):
    with patch("app.auth.get_current_user", return_value=_ADMIN_USER):
        response = client.get(new_path, follow_redirects=False)
    assert response.status_code == 200
    assert 'id="adminSidebarNav"' in response.text
    assert f'href="{new_path}"' in response.text


@pytest.mark.unit
@pytest.mark.parametrize("new_path", [new for _, new in _MOVED_PAGES])
def test_moved_page_redirects_non_admins(client, new_path: str):
    regular_user = {"id": "user-1", "email": "user@example.com", "is_admin": False}
    with patch("app.auth.get_current_user", return_value=regular_user):
        response = client.get(new_path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/"


@pytest.mark.unit
@pytest.mark.parametrize("new_path", [new for _, new in _MOVED_PAGES])
def test_moved_page_redirects_when_no_user(client, new_path: str):
    with patch("app.auth.get_current_user", return_value=None):
        response = client.get(new_path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/"


@pytest.mark.unit
def test_settings_audit_log_still_served_below_admin_settings(client):
    with patch("app.auth.get_current_user", return_value=_ADMIN_USER):
        response = client.get("/admin/settings/audit-log", follow_redirects=False)
    assert response.status_code == 200


@pytest.mark.unit
def test_registry_points_to_moved_pages():
    paths = {item.key: item.path for group in ADMIN_NAV for item in group.items}
    assert paths["settings"] == "/admin/settings"
    assert paths["status"] == "/admin/status"


@pytest.mark.unit
def test_main_menu_hides_admin_link_from_other_users(client):
    client.cookies.set("session", _session_cookie({"id": "u1", "email": "user@example.com", "is_admin": False}))
    response = client.get("/upload")
    assert response.status_code == 200
    assert 'href="/admin"' not in response.text
