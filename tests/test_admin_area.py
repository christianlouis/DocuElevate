"""Tests for the admin area: navigation registry and the /admin landing page."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings
from app.views.admin_nav import ADMIN_NAV, build_admin_nav

_TRANSLATIONS = Path(__file__).resolve().parent.parent / "frontend" / "translations"


@pytest.mark.unit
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
def test_every_admin_nav_entry_has_label_and_description(locale):
    translations = json.loads((_TRANSLATIONS / f"{locale}.json").read_text(encoding="utf-8"))
    for group in ADMIN_NAV:
        assert f"admin.group.{group.key}" in translations
        for item in group.items:
            assert f"admin.nav.{item.key}" in translations
            assert f"admin.desc.{item.key}" in translations


@pytest.mark.unit
def test_admin_nav_keys_and_paths_are_unique():
    items = [item for group in ADMIN_NAV for item in group.items]
    assert len({item.key for item in items}) == len(items)
    assert len({item.path for item in items}) == len(items)


@pytest.mark.unit
def test_switched_off_entries_and_empty_groups_are_hidden():
    with (
        patch.object(settings, "enable_factory_reset", False),
        patch.object(settings, "compliance_enabled", False),
        patch.object(settings, "multi_user_enabled", False),
    ):
        nav = build_admin_nav("/admin")
    keys = {item["key"] for group in nav for item in group["items"]}
    assert "system_reset" not in keys
    assert "compliance" not in keys
    assert "plans" not in keys
    assert "danger" not in {group["key"] for group in nav}

    with patch.object(settings, "enable_factory_reset", True):
        nav = build_admin_nav("/admin")
    assert "danger" in {group["key"] for group in nav}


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
    """The main menu carries one admin link; the page list lives in the admin area."""
    response = client.get("/upload")
    assert response.status_code == 200
    assert 'id="adminMenuContainer"' in response.text
    assert 'href="/admin/scheduled-jobs"' not in response.text
