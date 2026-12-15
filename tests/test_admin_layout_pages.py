"""Existing admin pages render inside the shared admin frame (issue #1406)."""

from unittest.mock import patch

import pytest

from app.config import settings

_ADMIN = {"id": "admin", "email": "admin@example.com", "preferred_username": "admin", "is_admin": True}
_MEMBER = {"id": "member", "email": "member@example.com", "preferred_username": "member", "is_admin": False}

# Every page moved into frontend/templates/admin/_layout.html.
ADMIN_FRAME_PAGES = [
    "/admin/users",
    "/admin/plans",
    "/admin/stripe-wizard",
    "/admin/credentials",
    "/admin/connections",
    "/admin/files",
    "/admin/queue",
    "/admin/scheduled-jobs",
    "/admin/compliance",
    "/admin/backup",
    "/admin/audit-logs",
    "/admin/settings/audit-log",
    "/admin/webhooks",
    "/admin/system-reset",
]


@pytest.mark.unit
@pytest.mark.parametrize("path", ADMIN_FRAME_PAGES)
def test_admin_page_renders_inside_admin_frame(client, path):
    """An administrator gets the page together with the admin sidebar."""
    with (
        patch("app.auth.get_current_user", return_value=_ADMIN),
        patch.object(settings, "enable_factory_reset", True),
        patch.object(settings, "multi_user_enabled", True),
    ):
        response = client.get(path, follow_redirects=False)
    assert response.status_code == 200
    assert 'id="adminSidebarNav"' in response.text
    # The frame marks the entry of the current page in the sidebar.  The Stripe wizard and
    # the settings audit log are reached from other pages and have no sidebar entry of their own.
    if path not in ("/admin/stripe-wizard", "/admin/settings/audit-log"):
        sidebar = response.text.split('id="adminSidebarNav"', 1)[1].split("</nav>", 1)[0]
        assert 'aria-current="page"' in sidebar
    # The frame's own <head> additions survive pages that define head_extra themselves.
    assert "[x-cloak]" in response.text


@pytest.mark.unit
@pytest.mark.parametrize("path", ADMIN_FRAME_PAGES)
def test_admin_page_still_redirects_non_admins(client, path):
    """Moving a page into the frame must not open it to ordinary users."""
    with (
        patch("app.auth.get_current_user", return_value=_MEMBER),
        patch.object(settings, "enable_factory_reset", True),
    ):
        response = client.get(path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/"
    assert "adminSidebarNav" not in response.text
