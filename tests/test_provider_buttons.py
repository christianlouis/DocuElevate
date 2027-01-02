"""The sign-in buttons of Google, Apple and others look the way these companies ask for."""

import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.utils.i18n import translate
from app.views.base import templates

PROVIDERS = {
    "google": {"name": "Google", "icon": "fab fa-google", "color": "red"},
    "apple": {"name": "Apple", "icon": "fab fa-apple", "color": "gray"},
    "microsoft": {"name": "Microsoft", "icon": "fab fa-microsoft", "color": "blue"},
}
STATIC = Path(__file__).parents[1] / "frontend" / "static"


def _button(key: str, text: str, href: str = "") -> str:
    module = templates.env.get_template("components/provider_button.html").module
    return str(module.provider_button(key, PROVIDERS[key], text, href))


@pytest.mark.unit
def test_button_uses_the_official_logo_and_not_a_font_icon():
    for key in ("google", "apple"):
        html = _button(key, f"Sign in with {PROVIDERS[key]['name']}", f"/social-login/{key}")
        assert f'class="provider-button provider-{key}" href="/social-login/{key}"' in html
        assert "fa-" not in html
    assert "fa-microsoft" in _button("microsoft", "Sign in with Microsoft", "/social-login/microsoft")
    assert '<button type="submit"' in _button("apple", "Continue with Apple")


@pytest.mark.unit
def test_every_logo_in_the_stylesheet_exists():
    css = (STATIC / "provider-buttons.css").read_text()
    logos = re.findall(r'url\("/static/([^"]+)"\)', css)
    assert len(set(logos)) == 3
    assert all((STATIC / logo).is_file() for logo in logos)


@pytest.mark.unit
@pytest.mark.parametrize("text", ["Se connecter avec", translate("auth.sign_in_with", "en", provider="Apple")])
def test_title_always_names_the_provider_once(text):
    assert _button("apple", text, "/x").count("Apple") == 1


@pytest.mark.unit
def test_german_titles_are_the_ones_apple_uses():
    assert translate("auth.sign_in_with", "de", provider="Apple") == "Mit Apple anmelden"
    assert translate("invite.continue_with", "de", provider="Apple") == "Mit Apple fortfahren"


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["off", "default_new"])
def test_sign_in_page_shows_the_buttons_in_both_interfaces(client, mode):
    from app.auth import login

    routes = list(client.app.router.routes)
    client.app.add_api_route("/login", login, methods=["GET"])  # has no route while the tests start without sign-in
    with (
        patch("app.auth.AUTH_ENABLED", True),
        patch("app.auth.SOCIAL_PROVIDERS", PROVIDERS),
        patch("app.config.settings.ui_interface_mode", mode),
    ):
        html = client.get("/login").text
    client.app.router.routes[:] = routes
    assert "/static/provider-buttons.css" in html
    assert ('data-interface="next"' in html) is (mode == "default_new")
    for key in PROVIDERS:
        assert f'class="provider-button provider-{key}" href="/social-login/{key}"' in html
